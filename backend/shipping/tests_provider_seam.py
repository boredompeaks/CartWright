"""F1 shipping seam pins: fake adapter e2e, parcel chain, boot checks, hook.

Literal oracles throughout: a pin names the exact AWB, price, event count or
status it expects, so a behaviour change cannot pass by coincidence. The
default (no adapters enabled) pins assert the pre-seam world is untouched.
"""

import os
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.test import (
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.utils import timezone

import config.settings as config_settings
from orders.lifecycle import LifecycleEvent
from orders.models import Order, OrderItem
from products.models import Product, ProductVariant
from shipping.booking_hook import book_shipment_on_sale_committed
from shipping.checks import _shipping_adapter_check
from shipping.fake import FakeShippingAdapter
from shipping.lifecycle import (
    book_shipment,
    sync_shipment_tracking,
)
from shipping.models import Shipment, ShipmentEvent, ShippingProvider
from shipping.parcel import build_parcel
from shipping.provider import (
    SHIPPING_ADAPTER_METHODS,
    CarrierScan,
    CodAmountMismatch,
    ShippingProviderRefused,
    UnknownCarrierStatus,
    get_adapter_for_code,
    get_shipping_adapters,
    validate_cod_collectable,
)

TS = timezone.now()


def scan(status, days=0):
    return CarrierScan(status=status, occurred_at=TS + timedelta(days=days))


def make_product(name="Attar", weight_grams=None, price="499.00"):
    return Product.objects.create(
        name=name,
        description="desc",
        price=Decimal(price),
        size=50,
        category="attar",
        weight_grams=weight_grams,
    )


def make_variant(product, name="50ml", weight_grams=None):
    return ProductVariant.objects.create(
        product=product, name=name, weight_grams=weight_grams
    )


def make_order(**overrides):
    from django.contrib.auth.models import User

    number = overrides.get("order_number", "ORD-2026-009901")
    buyer, _ = User.objects.get_or_create(
        username=f"seam-{number.lower()}",
        defaults={"email": f"{number.lower()}@example.com"},
    )
    fields = {
        "user": buyer,
        "order_number": "ORD-2026-009901",
        "full_name": "Seam Buyer",
        "phone": "9876500011",
        "address": "1 Rose Lane",
        "city": "Mumbai",
        "state": "Maharashtra",
        "pincode": "400001",
        "total_amount": Decimal("1048.99"),
        "status": "confirmed",
        "payment_status": "captured",
        "payment_method": "prepaid",
    }
    fields.update(overrides)
    return Order.objects.create(**fields)


def add_item(order, product, quantity=1, variant=None):
    return OrderItem.objects.create(
        order=order,
        product=product,
        variant=variant,
        product_name=product.name if product else "gone",
        price=Decimal("499.00"),
        quantity=quantity,
        subtotal=Decimal("499.00") * quantity,
    )


def fake_provider():
    return ShippingProvider.objects.create(
        code="fake", name="Fake", tracking_url_template=""
    )


class ParcelChainTests(TestCase):
    @override_settings(SHIPPING_DEFAULT_WEIGHT_GRAMS=500)
    def test_weight_fallback_chain_variant_then_product_then_setting(self):
        order = make_order()
        with_variant = make_product("A", weight_grams=300)
        variant = make_variant(with_variant, weight_grams=200)
        add_item(order, with_variant, quantity=2, variant=variant)  # 200*2
        product_only = make_product("B", weight_grams=300)
        add_item(order, product_only, quantity=1)  # 300
        neither = make_product("C")
        add_item(order, neither, quantity=1)  # setting 500
        parcel = build_parcel(order)
        self.assertEqual(parcel.weight_grams, 1200)
        self.assertEqual(parcel.dimensions_cm, (30, 20, 10))
        self.assertIsNone(parcel.cod_amount)

    @override_settings(SHIPPING_DEFAULT_WEIGHT_GRAMS=500)
    def test_zero_stored_weights_fall_through_the_chain(self):
        # task: PR212-delta1 -- a stored 0 is unset, not a 0 g parcel.
        order = make_order()
        product = make_product("A", weight_grams=300)
        zero_variant = make_variant(product, weight_grams=0)
        add_item(order, product, quantity=1, variant=zero_variant)  # 0 -> 300
        bare = make_product("B", weight_grams=0)
        add_item(order, bare, quantity=1)  # 0 -> setting 500
        self.assertEqual(build_parcel(order).weight_grams, 800)

    @override_settings(SHIPPING_DEFAULT_WEIGHT_GRAMS=500)
    def test_cod_order_carries_total_snapshot(self):
        order = make_order(payment_method="cod", payment_status="pending")
        add_item(order, make_product())
        self.assertEqual(build_parcel(order).cod_amount, Decimal("1048.99"))


class CodBindingTests(TestCase):
    def test_collectable_must_equal_order_total(self):
        order = make_order()
        self.assertEqual(
            validate_cod_collectable(order, Decimal("1048.99")),
            Decimal("1048.99"),
        )
        with self.assertRaises(CodAmountMismatch):
            validate_cod_collectable(order, Decimal("1048.98"))
        with self.assertRaises(CodAmountMismatch):
            validate_cod_collectable(order, None)


class CoreVocabularyTests(TestCase):
    def test_unknown_carrier_status_raises_never_guessed(self):
        with self.assertRaises(UnknownCarrierStatus):
            CarrierScan(status="teleported")
        with self.assertRaises(UnknownCarrierStatus):
            CarrierScan(status="DELIVERED")
        from shipping.provider import CarrierEvent

        with self.assertRaises(ValueError):
            CarrierEvent(awb="", status="delivered")

    def test_method_tuple_matches_fake(self):
        # task: PR212-delta1 -- `code` is part of conformance, not just methods.
        self.assertEqual(
            SHIPPING_ADAPTER_METHODS,
            (
                "code",
                "check_serviceability",
                "quote",
                "book_shipment",
                "cancel_shipment",
                "fetch_tracking",
                "verify_webhook_signature",
                "parse_webhook",
            ),
        )
        fake = FakeShippingAdapter()
        self.assertEqual(fake.code, "fake")
        for name in SHIPPING_ADAPTER_METHODS:
            if name != "code":
                self.assertTrue(callable(getattr(fake, name)), name)


class FakeAdapterTests(TestCase):
    def test_quote_and_serviceability_literals(self):
        fake = FakeShippingAdapter()
        self.assertEqual(fake.quote("400001", 500).price, Decimal("54.00"))
        self.assertEqual(fake.quote("400001", 1000).price, Decimal("59.00"))
        self.assertEqual(fake.quote("400001", 500).eta_days, 3)
        self.assertEqual(fake.quote("400001", 500).currency, "INR")
        ok = fake.check_serviceability("400001", 500)
        self.assertTrue(ok.serviceable)
        self.assertTrue(ok.cod_available)
        self.assertEqual(ok.eta_days, 3)
        self.assertTrue(fake.check_serviceability(" 400001 ", 500).serviceable)
        bad = fake.check_serviceability("40001", 500)
        self.assertFalse(bad.serviceable)
        self.assertFalse(bad.cod_available)
        self.assertIsNone(bad.eta_days)
        self.assertFalse(fake.check_serviceability("4000AB", 500).serviceable)
        self.assertFalse(fake.check_serviceability(None, 500).serviceable)

    def test_book_is_idempotent_per_order_and_records_pickup(self):
        order = make_order()
        add_item(order, make_product())
        fake = FakeShippingAdapter()
        with override_settings(
            SHIPPING_PICKUP_ADDRESS={"pincode": "400001"},
            SHIPPING_PICKUP_NAME="Warehouse",
        ):
            first = fake.book_shipment(order=order, parcel=build_parcel(order))
            second = fake.book_shipment(order=order, parcel=build_parcel(order))
        self.assertEqual(first.awb, f"FAKE{order.pk:08d}")
        self.assertEqual(first, second)
        self.assertEqual(
            first.label_url, f"https://fake.invalid/labels/FAKE{order.pk:08d}.pdf"
        )
        self.assertEqual(fake.last_pickup, {"pincode": "400001"})
        self.assertEqual(fake.last_pickup_name, "Warehouse")

    def test_book_rejects_cod_mismatch(self):
        from shipping.provider import Parcel

        order = make_order(payment_method="cod")
        add_item(order, make_product())
        bad = Parcel(
            weight_grams=500, dimensions_cm=(30, 20, 10), cod_amount=Decimal("1.00")
        )
        with self.assertRaises(CodAmountMismatch):
            FakeShippingAdapter().book_shipment(order=order, parcel=bad)

    def test_webhook_stub_round_trip_and_status_guard(self):
        fake = FakeShippingAdapter()
        self.assertTrue(fake.verify_webhook_signature(b"{}", {"X-Fake-Sig": "test"}))
        self.assertFalse(fake.verify_webhook_signature(b"{}", {"x-fake-sig": "nope"}))
        event = fake.parse_webhook(
            {"awb": "FAKE00000001", "status": "delivered", "location": "Hub"}
        )
        self.assertEqual(event.awb, "FAKE00000001")
        self.assertEqual(event.status, "delivered")
        self.assertEqual(event.scan.status, "delivered")
        self.assertEqual(event.location, "Hub")
        self.assertEqual(event.scan.location, "Hub")
        stamped = fake.parse_webhook(
            {
                "awb": "FAKE00000001",
                "status": "in_transit",
                "occurred_at": "2026-12-13T10:00:00+00:00",
            }
        )
        self.assertEqual(
            stamped.occurred_at,
            timezone.make_aware(timezone.datetime(2026, 12, 13, 10, 0, 0)),
        )
        with self.assertRaises(UnknownCarrierStatus):
            fake.parse_webhook({"awb": "FAKE00000001", "status": "weird"})
        from shipping.provider import ShippingProviderRefused

        with self.assertRaises(ShippingProviderRefused) as caught:
            fake.parse_webhook(["not", "a", "dict"])
        self.assertEqual(
            str(caught.exception), "fake webhook payload must be an object"
        )
        bare = fake.parse_webhook({"awb": "FAKE00000001", "status": "picked_up"})
        self.assertEqual(bare.location, "")

    def test_cancel_reports_what_it_cancelled(self):
        order = make_order()
        add_item(order, make_product())
        fake = FakeShippingAdapter()
        record = fake.book_shipment(order=order, parcel=build_parcel(order))
        self.assertTrue(fake.cancel_shipment(record.awb))
        self.assertIn(record.awb, fake.cancelled)
        self.assertFalse(fake.cancel_shipment(record.awb))


class E2ETrackingTests(TestCase):
    def setUp(self):
        self.provider = fake_provider()
        self.order = make_order()
        add_item(self.order, make_product())

    def _book(self, fake):
        return book_shipment(self.order, fake)

    def test_book_to_delivered_through_sync_order_status(self):
        fake = FakeShippingAdapter(
            scans=[scan("picked_up"), scan("in_transit", 1), scan("delivered", 3)]
        )
        shipment = self._book(fake)
        self.assertEqual(shipment.tracking_number, f"FAKE{self.order.pk:08d}")
        self.assertEqual(
            shipment.label_url,
            f"https://fake.invalid/labels/FAKE{self.order.pk:08d}.pdf",
        )
        self.assertEqual(shipment.status, "label_created")
        self.assertEqual(shipment.provider_id, self.provider.pk)

        events = sync_shipment_tracking(shipment, fake)
        self.assertEqual(len(events), 3)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "delivered")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "delivered")

    def test_multi_parcel_all_delivered_rule_preserved(self):
        fake = FakeShippingAdapter(scans=[scan("picked_up"), scan("delivered", 1)])
        first = self._book(fake)
        second = Shipment.objects.create(
            order=self.order, tracking_number="MANUAL-2", status="label_created"
        )
        sync_shipment_tracking(first, fake)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "shipped")
        second.status = "delivered"
        second.save(update_fields=["status"])
        ShipmentEvent.objects.create(
            shipment=second, from_status="label_created", to_status="delivered"
        )
        from shipping.lifecycle import sync_order_status

        sync_order_status(second)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "delivered")

    def test_same_scan_twice_appends_one_event(self):
        fake = FakeShippingAdapter(scans=[scan("in_transit", 1)])
        shipment = self._book(fake)
        self.assertEqual(len(sync_shipment_tracking(shipment, fake)), 1)
        shipment.refresh_from_db()
        self.assertEqual(len(sync_shipment_tracking(shipment, fake)), 0)
        self.assertEqual(
            ShipmentEvent.objects.filter(
                shipment=shipment, to_status="in_transit"
            ).count(),
            1,
        )

    def test_out_of_order_scan_never_moves_backwards(self):
        fake = FakeShippingAdapter(
            scans=[
                scan("in_transit", 1),
                scan("delivered", 2),
                scan("picked_up", 3),
            ]
        )
        shipment = self._book(fake)
        sync_shipment_tracking(shipment, fake)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "delivered")
        fake.set_scans([scan("in_transit", 4)])
        self.assertEqual(sync_shipment_tracking(shipment, fake), [])
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "delivered")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "delivered")

    def test_duplicate_and_stale_scans_mid_list_do_not_stop_the_walk(self):
        fake = FakeShippingAdapter(
            scans=[
                scan("in_transit", 1),
                scan("in_transit", 2),  # duplicate status: skipped, walk continues
                scan("picked_up", 3),  # stale (lower rank): skipped, walk continues
                scan("delivered", 4),
            ]
        )
        shipment = self._book(fake)
        events = sync_shipment_tracking(shipment, fake)
        self.assertEqual(
            [(e.from_status, e.to_status) for e in events],
            [("label_created", "in_transit"), ("in_transit", "delivered")],
        )
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "delivered")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "delivered")

    def test_exception_from_in_transit_still_records(self):
        fake = FakeShippingAdapter(scans=[scan("in_transit", 1), scan("exception", 2)])
        shipment = self._book(fake)
        events = sync_shipment_tracking(shipment, fake)
        self.assertEqual(
            [(e.from_status, e.to_status) for e in events],
            [("label_created", "in_transit"), ("in_transit", "exception")],
        )
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "exception")

    def test_exception_then_stale_in_transit_never_regresses(self):
        # task: PR212-delta1 -- exception outranks in_transit, so a late
        # in_transit scan cannot un-report the exception.
        fake = FakeShippingAdapter(scans=[scan("exception", 1), scan("in_transit", 2)])
        shipment = self._book(fake)
        events = sync_shipment_tracking(shipment, fake)
        self.assertEqual(
            [(e.from_status, e.to_status) for e in events],
            [("label_created", "exception")],
        )
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "exception")

    def test_permuted_scans_settle_on_best_status(self):
        # task: PR212-delta1 -- every ordering of the same scans ends at the
        # highest-information status reached, never a regressed one.
        cases = [
            (("in_transit", "exception"), "exception"),
            (("exception", "in_transit"), "exception"),
            (("picked_up", "exception", "in_transit"), "exception"),
            (("in_transit", "exception", "delivered"), "delivered"),
            (("exception", "delivered", "in_transit"), "delivered"),
            (("delivered", "exception", "in_transit"), "delivered"),
        ]
        for index, (words, expected) in enumerate(cases):
            with self.subTest(words=words):
                order = make_order(order_number=f"ORD-2026-00993{index}")
                add_item(order, make_product(f"P{index}"))
                fake = FakeShippingAdapter(
                    scans=[scan(word, day) for day, word in enumerate(words, 1)]
                )
                shipment = book_shipment(order, fake)
                sync_shipment_tracking(shipment, fake)
                shipment.refresh_from_db()
                self.assertEqual(shipment.status, expected)

    def test_rebook_same_order_returns_same_shipment(self):
        fake = FakeShippingAdapter()
        first = self._book(fake)
        second = self._book(fake)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Shipment.objects.filter(order=self.order).count(), 1)

    def test_long_provider_name_still_books_at_carrier_width(self):
        self.provider.name = "F" * 100
        self.provider.save(update_fields=["name"])
        shipment = self._book(FakeShippingAdapter())
        self.assertEqual(shipment.carrier, "F" * 60)

    def test_booking_without_provider_row_is_loud(self):
        self.provider.delete()
        with self.assertRaises(LookupError):
            self._book(FakeShippingAdapter())


class BootCheckTests(TestCase):
    @override_settings(SHIPPING_PROVIDER_ADAPTERS=[])
    def test_empty_list_is_clean(self):
        self.assertEqual(_shipping_adapter_check(None), [])
        self.assertEqual(get_shipping_adapters(), ())

    @override_settings(
        SHIPPING_PROVIDER_ADAPTERS=["shipping.tests_provider_seam.GhostAdapter"]
    )
    def test_bogus_import_path_fails_e001(self):
        errors = _shipping_adapter_check(None)
        self.assertEqual([e.id for e in errors], ["shipping.E001"])

    @override_settings(
        SHIPPING_PROVIDER_ADAPTERS=["shipping.nonexistent_module.FakeShippingAdapter"]
    )
    def test_unimportable_module_fails_e001(self):
        errors = _shipping_adapter_check(None)
        self.assertEqual([e.id for e in errors], ["shipping.E001"])

    @override_settings(
        SHIPPING_PROVIDER_ADAPTERS=["shipping.tests_provider_seam.PartialAdapter"]
    )
    def test_non_conforming_adapter_fails_e002(self):
        errors = _shipping_adapter_check(None)
        self.assertEqual([e.id for e in errors], ["shipping.E002"])
        self.assertIn("book_shipment", errors[0].msg)
        self.assertNotIn("quote,", errors[0].msg)

    @override_settings(
        SHIPPING_PROVIDER_ADAPTERS=["shipping.tests_provider_seam.CodelessFakeAdapter"]
    )
    def test_method_complete_but_codeless_adapter_fails_e002(self):
        # task: PR212-delta1 -- all seven methods, no `code`: must not boot.
        self.assertEqual(FakeShippingAdapter.code, "fake")
        errors = _shipping_adapter_check(None)
        self.assertEqual([e.id for e in errors], ["shipping.E002"])
        self.assertIn("code", errors[0].msg)

    @override_settings(SHIPPING_PROVIDER_ADAPTERS=["shipping.fake.FakeShippingAdapter"])
    def test_conforming_fake_is_clean(self):
        self.assertEqual(_shipping_adapter_check(None), [])

    @override_settings(SHIPPING_PROVIDER_ADAPTERS=["shipping.fake.FakeShippingAdapter"])
    def test_adapter_resolves_by_code(self):
        adapter = get_adapter_for_code("fake")
        self.assertIsInstance(adapter, FakeShippingAdapter)
        self.assertEqual(adapter.code, "fake")
        self.assertIsNone(get_adapter_for_code("shiprocket"))

    @override_settings(SHIPPING_PROVIDER_ADAPTERS=[])
    def test_no_adapter_resolves_when_none_configured(self):
        self.assertIsNone(get_adapter_for_code("fake"))

    @override_settings(
        SHIPPING_PROVIDER_ADAPTERS=["shipping.tests_provider_seam.PartialAdapter"]
    )
    def test_codeless_adapter_never_matches_and_never_raises(self):
        # PartialAdapter has no ``code`` attribute: resolution must skip it.
        self.assertIsNone(get_adapter_for_code("fake"))


class SettingsEnvHelperTests(TestCase):
    """Direct pins for the settings env parsers (auditor gate fix).

    override_settings never exercises these: they run at import time against
    os.environ, so mutants in their bodies survive any override-based test.
    Housed here (not tests.test_settings_security) so the seam mutmut
    runner labels reach them.
    """

    def _env(self, name, value):
        """patch.dict context: value None means the variable is unset."""
        env = dict(os.environ)
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
        return patch.dict(os.environ, env, clear=True)

    def test_dotted_path_list_valid_comma_list_is_exact(self):
        with self._env(
            "SHIPPING_PROVIDER_ADAPTERS",
            "shipping.fake.FakeShippingAdapter, orders.provider.RazorpayAdapter",
        ):
            self.assertEqual(
                config_settings._env_dotted_path_list("SHIPPING_PROVIDER_ADAPTERS"),
                [
                    "shipping.fake.FakeShippingAdapter",
                    "orders.provider.RazorpayAdapter",
                ],
            )

    def test_dotted_path_list_strips_padding_and_drops_blanks(self):
        with self._env(
            "SHIPPING_PROVIDER_ADAPTERS", " shipping.fake.FakeShippingAdapter ,, "
        ):
            self.assertEqual(
                config_settings._env_dotted_path_list("SHIPPING_PROVIDER_ADAPTERS"),
                ["shipping.fake.FakeShippingAdapter"],
            )

    def test_dotted_path_list_unset_and_empty_are_empty(self):
        with self._env("SHIPPING_PROVIDER_ADAPTERS", None):
            self.assertEqual(
                config_settings._env_dotted_path_list("SHIPPING_PROVIDER_ADAPTERS"),
                [],
            )
        with self._env("SHIPPING_PROVIDER_ADAPTERS", ""):
            self.assertEqual(
                config_settings._env_dotted_path_list("SHIPPING_PROVIDER_ADAPTERS"),
                [],
            )
        with self._env("SHIPPING_PROVIDER_ADAPTERS", " , ,"):
            self.assertEqual(
                config_settings._env_dotted_path_list("SHIPPING_PROVIDER_ADAPTERS"),
                [],
            )

    def test_dotted_path_list_malformed_entry_raises(self):
        for bad in ("not-a-path", "shipping..fake", "shipping.fake.Fake Adapter"):
            with self._env("SHIPPING_PROVIDER_ADAPTERS", bad):
                with self.assertRaises(ImproperlyConfigured):
                    config_settings._env_dotted_path_list("SHIPPING_PROVIDER_ADAPTERS")
        with self._env(
            "SHIPPING_PROVIDER_ADAPTERS",
            "shipping.fake.FakeShippingAdapter, bogus",
        ):
            with self.assertRaises(ImproperlyConfigured) as caught:
                config_settings._env_dotted_path_list("SHIPPING_PROVIDER_ADAPTERS")
            self.assertEqual(
                str(caught.exception),
                "SHIPPING_PROVIDER_ADAPTERS entries must be importable "
                "dotted Python paths; got 'bogus'.",
            )

    def test_dimensions_cm_valid_value_is_exact_tuple(self):
        with self._env("SHIPPING_DEFAULT_DIMENSIONS_CM", "40x30x20"):
            self.assertEqual(
                config_settings._env_dimensions_cm(
                    "SHIPPING_DEFAULT_DIMENSIONS_CM", (30, 20, 10)
                ),
                (40, 30, 20),
            )
        with self._env("SHIPPING_DEFAULT_DIMENSIONS_CM", "35X25X15"):
            self.assertEqual(
                config_settings._env_dimensions_cm(
                    "SHIPPING_DEFAULT_DIMENSIONS_CM", (30, 20, 10)
                ),
                (35, 25, 15),
            )

    def test_dimensions_cm_unset_and_empty_use_fallback_silently(self):
        with self._env("SHIPPING_DEFAULT_DIMENSIONS_CM", None):
            with self.assertNoLogs("config.settings", level="WARNING"):
                self.assertEqual(
                    config_settings._env_dimensions_cm(
                        "SHIPPING_DEFAULT_DIMENSIONS_CM", (30, 20, 10)
                    ),
                    (30, 20, 10),
                )
        with self._env("SHIPPING_DEFAULT_DIMENSIONS_CM", ""):
            with self.assertNoLogs("config.settings", level="WARNING"):
                self.assertEqual(
                    config_settings._env_dimensions_cm(
                        "SHIPPING_DEFAULT_DIMENSIONS_CM", (30, 20, 10)
                    ),
                    (30, 20, 10),
                )

    def test_dimensions_cm_one_cm_is_a_valid_dimension(self):
        with self._env("SHIPPING_DEFAULT_DIMENSIONS_CM", "1x1x1"):
            self.assertEqual(
                config_settings._env_dimensions_cm(
                    "SHIPPING_DEFAULT_DIMENSIONS_CM", (30, 20, 10)
                ),
                (1, 1, 1),
            )

    def test_dimensions_cm_invalid_values_use_fallback_with_warning(self):
        for bad in ("40x30", "40x0x20", "40x-5x20", "axb", "40x30x20x10"):
            with self._env("SHIPPING_DEFAULT_DIMENSIONS_CM", bad):
                with self.assertLogs("config.settings", level="WARNING") as logs:
                    self.assertEqual(
                        config_settings._env_dimensions_cm(
                            "SHIPPING_DEFAULT_DIMENSIONS_CM", (30, 20, 10)
                        ),
                        (30, 20, 10),
                    )
                self.assertEqual(
                    logs.output[0].split("config.settings:")[-1],
                    f"Ignoring SHIPPING_DEFAULT_DIMENSIONS_CM value '{bad}'; "
                    "using (30, 20, 10)",
                )

    def test_json_dict_valid_object_is_exact_dict(self):
        with self._env(
            "SHIPPING_PICKUP_ADDRESS", '{"pincode": "400001", "city": "Mumbai"}'
        ):
            self.assertEqual(
                config_settings._env_json_dict("SHIPPING_PICKUP_ADDRESS"),
                {"pincode": "400001", "city": "Mumbai"},
            )

    def test_json_dict_unset_and_empty_are_empty_dict_silently(self):
        with self._env("SHIPPING_PICKUP_ADDRESS", None):
            with self.assertNoLogs("config.settings", level="WARNING"):
                self.assertEqual(
                    config_settings._env_json_dict("SHIPPING_PICKUP_ADDRESS"), {}
                )
        with self._env("SHIPPING_PICKUP_ADDRESS", ""):
            with self.assertNoLogs("config.settings", level="WARNING"):
                self.assertEqual(
                    config_settings._env_json_dict("SHIPPING_PICKUP_ADDRESS"), {}
                )

    def test_json_dict_invalid_and_non_object_fall_back_to_empty_with_warning(self):
        for bad in ("{nope", "[1, 2]", '"just-a-string"', "42"):
            with self._env("SHIPPING_PICKUP_ADDRESS", bad):
                with self.assertLogs("config.settings", level="WARNING") as logs:
                    self.assertEqual(
                        config_settings._env_json_dict("SHIPPING_PICKUP_ADDRESS"),
                        {},
                    )
                self.assertEqual(
                    logs.output[0].split("config.settings:")[-1],
                    "Ignoring unparseable SHIPPING_PICKUP_ADDRESS value; using {}",
                )


class PartialAdapter:
    """Deliberately non-conforming: only one of the seven methods."""

    def quote(self, pincode, weight_grams, cod=False):
        return None


class CodelessFakeAdapter(FakeShippingAdapter):
    """Every method present, but no provider code (PR212-delta1 pin)."""

    code = None


class ProbeAdapterA(FakeShippingAdapter):
    """Counting fake for the multi-adapter hook pins (PR212-delta1)."""

    code = "probe_a"
    fail = False
    attempts = 0

    def book_shipment(self, *, order, parcel):
        type(self).attempts += 1
        if type(self).fail:
            # PR215-delta1: definitive refusal falls through; ambiguous
            # (default Unavailable) parks needs_attention instead.
            raise ShippingProviderRefused("probe_a refused")
        return super().book_shipment(order=order, parcel=parcel)


class ProbeAdapterB(FakeShippingAdapter):
    """Second counting fake for the multi-adapter hook pins (PR212-delta1)."""

    code = "probe_b"
    fail = False
    attempts = 0

    def book_shipment(self, *, order, parcel):
        type(self).attempts += 1
        if type(self).fail:
            raise ShippingProviderRefused("probe_b refused")
        return super().book_shipment(order=order, parcel=parcel)


class ConfirmationHookTests(TestCase):
    def setUp(self):
        self.order = make_order()
        add_item(self.order, make_product())

    def _event(self):
        return LifecycleEvent(
            event="order.sale_committed",
            order_pk=self.order.pk,
            gateway_payment_id=None,
            amount_minor=None,
            source="test",
        )

    @override_settings(SHIPPING_PROVIDER_ADAPTERS=[])
    def test_hook_is_noop_without_adapters(self):
        book_shipment_on_sale_committed(self._event())
        self.assertEqual(Shipment.objects.filter(order=self.order).count(), 0)

    @override_settings(SHIPPING_PROVIDER_ADAPTERS=["shipping.fake.FakeShippingAdapter"])
    def test_hook_books_with_fake_enabled(self):
        # F2 durable booking (owner ruling): the hook persists intent only
        # -- no carrier call -- and the worker task completes the booking.
        from unittest import mock

        from shipping.tasks import book_shipment_task

        fake_provider()
        with mock.patch.object(book_shipment_task, "delay") as delay:
            book_shipment_on_sale_committed(self._event())
        shipment = Shipment.objects.get(order=self.order)
        self.assertEqual(shipment.tracking_number, f"fake-{self.order.pk}")
        self.assertEqual(shipment.provider_order_id, f"fake-{self.order.pk}")
        self.assertEqual(shipment.status, "label_created")
        self.assertIsNone(shipment.label_url)
        self.assertEqual(shipment.internal_note, "booking queued")
        delay.assert_called_once_with(shipment.pk)
        book_shipment_on_sale_committed(self._event())
        self.assertEqual(Shipment.objects.filter(order=self.order).count(), 1)
        book_shipment_task.run(shipment.pk)
        shipment.refresh_from_db()
        self.assertEqual(shipment.tracking_number, f"FAKE{self.order.pk:08d}")
        self.assertIsNotNone(shipment.label_url)

    @override_settings(SHIPPING_PROVIDER_ADAPTERS=["shipping.fake.FakeShippingAdapter"])
    def test_hook_books_the_named_order_not_another(self):
        fake_provider()
        other = make_order(order_number="ORD-2026-009903")
        add_item(other, make_product("Other"))
        book_shipment_on_sale_committed(
            LifecycleEvent(
                event="order.sale_committed",
                order_pk=other.pk,
                gateway_payment_id=None,
                amount_minor=None,
                source="test",
            )
        )
        self.assertEqual(Shipment.objects.filter(order=other).count(), 1)
        self.assertEqual(Shipment.objects.filter(order=self.order).count(), 0)
        # A payload without an order pk books nothing and raises nothing.
        book_shipment_on_sale_committed(
            LifecycleEvent(
                event="order.sale_committed",
                order_pk=None,
                gateway_payment_id=None,
                amount_minor=None,
                source="test",
            )
        )
        self.assertEqual(Shipment.objects.filter(order=other).count(), 1)

    @override_settings(SHIPPING_PROVIDER_ADAPTERS=["shipping.fake.FakeShippingAdapter"])
    def test_hook_logs_error_and_leaves_order_when_no_provider_row(self):
        with self.assertLogs("shipping.lifecycle", level="ERROR"):
            book_shipment_on_sale_committed(self._event())
        self.assertEqual(Shipment.objects.filter(order=self.order).count(), 0)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "confirmed")


class MultiAdapterHookTests(TestCase):
    """Configured adapters are tried in order; first success wins, once."""

    def setUp(self):
        self.order = make_order()
        add_item(self.order, make_product())
        for cls in (ProbeAdapterA, ProbeAdapterB):
            cls.attempts = 0
            cls.fail = False
        ShippingProvider.objects.create(
            code="probe_a", name="Probe A", tracking_url_template=""
        )
        ShippingProvider.objects.create(
            code="probe_b", name="Probe B", tracking_url_template=""
        )

    def _event(self):
        return LifecycleEvent(
            event="order.sale_committed",
            order_pk=self.order.pk,
            gateway_payment_id=None,
            amount_minor=None,
            source="test",
        )

    def _hook_and_intent(self):
        """Fire the hook (worker enqueue stubbed) and return the intent row."""
        from unittest import mock

        from shipping.tasks import book_shipment_task

        with mock.patch.object(book_shipment_task, "delay"):
            book_shipment_on_sale_committed(self._event())
        return Shipment.objects.get(order=self.order)

    @override_settings(
        SHIPPING_PROVIDER_ADAPTERS=[
            "shipping.tests_provider_seam.ProbeAdapterA",
            "shipping.tests_provider_seam.ProbeAdapterB",
        ]
    )
    def test_first_success_wins_and_second_is_never_consulted(self):
        from shipping.tasks import book_shipment_task

        intent = self._hook_and_intent()
        # The hook made no carrier call: intent under the first adapter.
        self.assertEqual(ProbeAdapterA.attempts, 0)
        self.assertEqual(intent.provider.code, "probe_a")
        book_shipment_task.run(intent.pk)
        self.assertEqual(ProbeAdapterA.attempts, 1)
        self.assertEqual(ProbeAdapterB.attempts, 0)
        shipment = Shipment.objects.get(order=self.order)
        self.assertEqual(shipment.provider.code, "probe_a")
        self.assertEqual(Shipment.objects.filter(order=self.order).count(), 1)

    @override_settings(
        SHIPPING_PROVIDER_ADAPTERS=[
            "shipping.tests_provider_seam.ProbeAdapterA",
            "shipping.tests_provider_seam.ProbeAdapterB",
        ]
    )
    def test_first_failure_falls_through_to_second_adapter(self):
        from shipping.tasks import book_shipment_task

        ProbeAdapterA.fail = True
        intent = self._hook_and_intent()
        with self.assertLogs("shipping.tasks", level="WARNING"):
            book_shipment_task.run(intent.pk)
        self.assertEqual(ProbeAdapterA.attempts, 1)
        self.assertEqual(ProbeAdapterB.attempts, 1)
        shipment = Shipment.objects.get(order=self.order)
        self.assertEqual(shipment.provider.code, "probe_b")
        self.assertEqual(Shipment.objects.filter(order=self.order).count(), 1)

    @override_settings(
        SHIPPING_PROVIDER_ADAPTERS=[
            "shipping.tests_provider_seam.ProbeAdapterA",
            "shipping.tests_provider_seam.ProbeAdapterB",
        ]
    )
    def test_every_adapter_failing_dead_letters_the_intent(self):
        from shipping.tasks import book_shipment_task

        ProbeAdapterA.fail = True
        ProbeAdapterB.fail = True
        intent = self._hook_and_intent()
        book_shipment_task.push_request(retries=5)
        try:
            with self.assertLogs("shipping.tasks", level="ERROR"):
                book_shipment_task.run(intent.pk)
        finally:
            book_shipment_task.pop_request()
        self.assertEqual(ProbeAdapterA.attempts, 1)
        self.assertEqual(ProbeAdapterB.attempts, 1)
        # No AWB booked: the intent row dead-letters for staff, order intact.
        intent.refresh_from_db()
        self.assertEqual(intent.tracking_number, f"probe_a-{self.order.pk}")
        self.assertIn("booking failed", intent.internal_note)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "confirmed")


class WsgiShippingPreflightTests(SimpleTestCase):
    """A direct WSGI boot must refuse a bogus shipping adapter (orders parity)."""

    def _boot_wsgi(self, adapters_env):
        env = {**os.environ, "DJANGO_DEBUG": "true", "DJANGO_ENV": "local"}
        env.pop("SHIPPING_PROVIDER_ADAPTERS", None)
        env.pop("PAYMENT_PROVIDER_ADAPTER", None)
        if adapters_env is not None:
            env["SHIPPING_PROVIDER_ADAPTERS"] = adapters_env
        return subprocess.run(
            [sys.executable, "-c", "import config.wsgi; print('WSGI_OK')"],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(settings.BASE_DIR),
            timeout=120,
            check=False,
        )

    def test_a_bogus_shipping_adapter_refuses_the_boot(self):
        out = self._boot_wsgi("shipping.nonexistent.FakeShippingAdapter")
        self.assertNotEqual(out.returncode, 0, out.stderr)
        self.assertIn("shipping.E001", out.stderr)

    def test_a_non_conforming_shipping_adapter_refuses_the_boot(self):
        out = self._boot_wsgi("shipping.tests_provider_seam.PartialAdapter")
        self.assertNotEqual(out.returncode, 0, out.stderr)
        self.assertIn("shipping.E002", out.stderr)

    def test_the_valid_fake_boots(self):
        out = self._boot_wsgi("shipping.fake.FakeShippingAdapter")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("WSGI_OK", out.stdout)


class ConfirmationHookOnCommitTests(TransactionTestCase):
    @override_settings(SHIPPING_PROVIDER_ADAPTERS=["shipping.fake.FakeShippingAdapter"])
    def test_sale_committed_emit_books_after_commit(self):
        from django.apps import apps

        from orders import lifecycle

        # Clear first so this pins ready()'s own registration, not whichever
        # hook the boot-time ready() left behind.
        lifecycle._HOOKS.clear()
        self.addCleanup(lifecycle._HOOKS.clear)
        apps.get_app_config("shipping").ready()
        self.assertIn(
            book_shipment_on_sale_committed,
            lifecycle.hooks_for("order.sale_committed"),
        )
        fake_provider()
        order = make_order(order_number="ORD-2026-009902")
        add_item(order, make_product())
        with transaction.atomic():
            from orders.lifecycle import emit

            emit(
                "order.sale_committed",
                LifecycleEvent(
                    event="order.sale_committed",
                    order_pk=order.pk,
                    gateway_payment_id=None,
                    amount_minor=None,
                    source="test",
                ),
            )
            self.assertEqual(Shipment.objects.filter(order=order).count(), 0)
        # After commit the hook has persisted intent (no carrier call yet);
        # the worker task then lands the booking.
        from shipping.tasks import book_shipment_task

        shipment = Shipment.objects.get(order=order)
        self.assertEqual(shipment.tracking_number, f"fake-{order.pk}")
        book_shipment_task.run(shipment.pk)
        shipment.refresh_from_db()
        self.assertEqual(shipment.tracking_number, f"FAKE{order.pk:08d}")
