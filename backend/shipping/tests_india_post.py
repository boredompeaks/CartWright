"""F5: India Post is a manual provider row, OFF by default, no live API.

Literal oracles: the seeded row's exact fields, checkout quotes and beat
keys with the row present, the manual AWB the admin flow files, and the
COD/stock literals after scans driven through ``append_carrier_scan``
(the one scan funnel) on India Post parcels.
"""

import importlib
import json
import os
import subprocess
import sys
from decimal import Decimal
from types import SimpleNamespace

from django.apps import apps as django_apps
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.test import SimpleTestCase, TestCase, override_settings

from common.roles import ROLE_ADMIN, ROLE_SUPPORT
from common.testing import ApiTestCase
from orders.models import Order, OrderItem
from products.models import ProductVariant, StockMovement
from shipping.booking_hook import book_shipment_on_sale_committed
from shipping.checks import _shipping_adapter_check
from shipping.lifecycle import append_carrier_scan
from shipping.models import (
    Shipment,
    ShipmentEvent,
    ShippingMethod,
    ShippingProvider,
    ShippingRate,
)
from shipping.pricing import shipping_options
from shipping.provider import CarrierScan, get_adapter_for_code, get_shipping_adapters
from shipping.serializers import ShipmentTrackingSerializer

MIGRATION = importlib.import_module("shipping.migrations.0007_seed_india_post_provider")

TEST_PASSWORD = "S3cure-Passphrase!"
SHIPMENT_ADD = "/admin/shipping/shipment/add/"
PROVIDER_CHANGE = "/admin/shipping/shippingprovider/{}/change/"
AWB = "CP123456789IN"


def make_role_user(role, username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def india_post_row():
    return ShippingProvider.objects.get(code="india_post")


class IndiaPostSeedMigrationTests(TestCase):
    def test_the_migrated_database_carries_the_row_off_with_a_blank_template(self):
        row = india_post_row()
        self.assertEqual(row.name, "India Post")
        self.assertEqual(str(row), "India Post")
        self.assertFalse(row.is_active)
        self.assertEqual(row.tracking_url_template, "")
        self.assertEqual(ShippingProvider.objects.filter(code="india_post").count(), 1)

    def test_forward_recreates_the_row_inactive_after_deletion(self):
        india_post_row().delete()
        MIGRATION.seed_india_post_provider(django_apps, None)
        row = india_post_row()
        self.assertEqual(row.name, "India Post")
        self.assertFalse(row.is_active)
        self.assertEqual(row.tracking_url_template, "")

    def test_forward_is_idempotent_and_never_overwrites_an_operator_row(self):
        row = india_post_row()
        row.is_active = True
        row.tracking_url_template = "https://track.example.test/{tracking_number}"
        row.save(update_fields=["is_active", "tracking_url_template"])
        MIGRATION.seed_india_post_provider(django_apps, None)
        MIGRATION.seed_india_post_provider(django_apps, None)
        row.refresh_from_db()
        self.assertEqual(ShippingProvider.objects.filter(code="india_post").count(), 1)
        self.assertTrue(row.is_active)
        self.assertEqual(
            row.tracking_url_template, "https://track.example.test/{tracking_number}"
        )

    def test_reverse_preserves_a_preexisting_operator_row_and_its_settings(self):
        # Devin round: get_or_create cannot tell a seeded row from an
        # operator's, so downgrade must never delete either one's settings.
        row = india_post_row()
        row.is_active = True
        row.tracking_url_template = "https://track.example.test/{tracking_number}"
        row.save(update_fields=["is_active", "tracking_url_template"])
        MIGRATION.seed_india_post_provider(django_apps, None)
        MIGRATION.unseed_india_post_provider(django_apps, None)
        row.refresh_from_db()
        self.assertTrue(row.is_active)
        self.assertEqual(
            row.tracking_url_template, "https://track.example.test/{tracking_number}"
        )
        # The seeded (inactive, unlinked) row also survives reversal.
        row.is_active = False
        row.tracking_url_template = ""
        row.save(update_fields=["is_active", "tracking_url_template"])
        MIGRATION.unseed_india_post_provider(django_apps, None)
        self.assertTrue(ShippingProvider.objects.filter(code="india_post").exists())


class IndiaPostDisabledTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("ip-disabled-buyer")

    def _order(self, number="ORD-2026-IPD01"):
        return Order.objects.create(
            user=self.buyer,
            order_number=number,
            full_name="Ip Buyer",
            phone="9876500011",
            address="1 Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1000.00"),
        )

    @override_settings(SHIPPING_PROVIDER_ADAPTERS=[])
    def test_no_adapter_answers_for_india_post_in_either_row_state(self):
        self.assertEqual(get_shipping_adapters(), ())
        self.assertIsNone(get_adapter_for_code("india_post"))
        row = india_post_row()
        row.is_active = True
        row.save(update_fields=["is_active", "updated_at"])
        # Activating the manual row mints no adapter: still no auto-booking,
        # no quote path, no cancel path can ever resolve for this carrier.
        self.assertIsNone(get_adapter_for_code("india_post"))

    @override_settings(SHIPPING_PROVIDER_ADAPTERS=[])
    def test_sale_committed_books_nothing_with_the_row_active(self):
        row = india_post_row()
        row.is_active = True
        row.save(update_fields=["is_active", "updated_at"])
        order = self._order()
        book_shipment_on_sale_committed(SimpleNamespace(order_pk=order.pk))
        self.assertEqual(Shipment.objects.filter(order=order).count(), 0)

    def test_checkout_quote_is_the_literal_static_rate_with_the_row_present(self):
        standard = ShippingMethod.objects.create(code="standard", name="Standard")
        ShippingRate.objects.create(
            method=standard,
            amount=Decimal("49.00"),
            region="Maharashtra",
            postal_code_prefix="400",
        )
        expected = [("standard", Decimal("49.00"))]
        for active in (False, True):
            with self.subTest(active=active):
                row = india_post_row()
                row.is_active = active
                row.save(update_fields=["is_active", "updated_at"])
                quotes = shipping_options(region="Maharashtra", postal_code="400001")
                self.assertEqual([(q.method_code, q.amount) for q in quotes], expected)

    @override_settings(SHIPPING_PROVIDER_ADAPTERS=[])
    def test_the_boot_check_is_clean_without_any_india_post_setting(self):
        # No credential/currency invariant exists for a manual row, so no
        # shipping.E00x check is owed: the empty adapter list is clean.
        self.assertEqual(_shipping_adapter_check(None), [])


class IndiaPostBeatTests(SimpleTestCase):
    def test_default_beat_schedule_carries_no_tracking_poll(self):
        env = {**os.environ, "DJANGO_DEBUG": "true", "DJANGO_ENV": "local"}
        for name in (
            "SHIPPING_PROVIDER_ADAPTERS",
            "SHIPROCKET_ENABLED",
            "DELHIVERY_ENABLED",
        ):
            env.pop(name, None)
        out = subprocess.run(
            [
                sys.executable,
                "-c",
                "import config.wsgi;"
                "from django.conf import settings;"
                "print(sorted(settings.CELERY_BEAT_EXTRA_SCHEDULE))",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(settings.BASE_DIR),
            timeout=120,
            check=False,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(
            out.stdout.strip().splitlines()[-1],
            "['collect_drift_metrics', 'collect_load_metrics', "
            "'drain_recorded_captures', 'drain_recorded_refunds', "
            "'drain_sale_cleanups', 'heal_stranded_captures', 'purge_payment_events', "
            "'reconcile_held_capture_refunds', 'reconcile_payments', "
            "'sweep_refund_reservations']",
        )


class IndiaPostManualAdminTests(ApiTestCase):
    def setUp(self):
        self.support = make_role_user(ROLE_SUPPORT, "ip-support")
        self.chief = make_role_user(ROLE_ADMIN, "ip-chief")
        self.buyer = self.make_user("ip-admin-buyer")
        self.order = Order.objects.create(
            user=self.buyer,
            order_number="ORD-2026-IPADM",
            full_name="Ip Admin",
            phone="9876500011",
            address="1 Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal("499.00"),
        )

    def _add_payload(self, **fields):
        payload = {
            "order": self.order.pk,
            "tracking_number": "",
            "carrier": "",
            "provider": "",
            "status": Shipment.Status.LABEL_CREATED,
            "estimated_delivery": "",
            "internal_note": "",
            "_save": "Save",
        }
        payload.update(fields)
        return payload

    def test_the_disabled_row_is_not_offered_or_accepted_in_the_awb_form(self):
        row = india_post_row()
        self.assertFalse(row.is_active)
        self.client.force_login(self.support)
        form = self.client.get(SHIPMENT_ADD)
        self.assertEqual(form.status_code, 200)
        self.assertNotContains(
            form, f'<option value="{row.pk}">India Post</option>', html=True
        )
        res = self.client.post(
            SHIPMENT_ADD,
            self._add_payload(tracking_number=AWB, provider=row.pk),
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Shipment.objects.filter(tracking_number=AWB).exists())

    def test_enabled_row_files_a_manual_awb_parcel_with_one_creation_event(self):
        row = india_post_row()
        row.is_active = True
        row.save(update_fields=["is_active", "updated_at"])
        self.client.force_login(self.support)
        form = self.client.get(SHIPMENT_ADD)
        self.assertContains(
            form, f'<option value="{row.pk}">India Post</option>', html=True
        )
        res = self.client.post(
            SHIPMENT_ADD,
            self._add_payload(tracking_number=AWB, provider=row.pk),
        )
        self.assertEqual(res.status_code, 302, getattr(res, "context", None))
        parcel = Shipment.objects.get(tracking_number=AWB)
        self.assertEqual(parcel.order_id, self.order.pk)
        self.assertEqual(parcel.provider.code, "india_post")
        self.assertEqual(parcel.carrier, "")
        self.assertEqual(parcel.status, "label_created")
        self.assertIsNone(parcel.cod_amount)
        self.assertIsNone(parcel.provider_order_id)
        # Blank seeded template: no link until staff set one in admin.
        self.assertIsNone(parcel.tracking_url)
        events = list(parcel.events.values_list("from_status", "to_status"))
        self.assertEqual(events, [(None, "label_created")])

    def test_staff_set_template_renders_the_customer_link_without_leaks(self):
        row = india_post_row()
        row.is_active = True
        row.tracking_url_template = "https://track.example.test/{tracking_number}"
        row.save(update_fields=["is_active", "tracking_url_template", "updated_at"])
        parcel = Shipment.objects.create(
            order=self.order, tracking_number=AWB, provider=row
        )
        self.assertEqual(parcel.tracking_url, f"https://track.example.test/{AWB}")
        body = ShipmentTrackingSerializer(parcel).data
        self.assertEqual(body["provider"], "india_post")
        self.assertEqual(body["tracking_url"], f"https://track.example.test/{AWB}")
        rendered = json.dumps(body)
        for hidden in ("tracking_url_template", "is_active", "internal_note"):
            with self.subTest(hidden=hidden):
                self.assertNotIn(hidden, rendered)

    def test_provider_admin_refuses_an_unsafe_template_for_the_row(self):
        row = india_post_row()
        self.client.force_login(self.chief)
        res = self.client.post(
            PROVIDER_CHANGE.format(row.pk),
            {
                "name": "India Post",
                "code": "india_post",
                "tracking_url_template": "javascript:alert({tracking_number})",
                "is_active": "on",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.tracking_url_template, "")
        self.assertFalse(row.is_active)

    def test_a_retired_row_stays_on_its_existing_parcel(self):
        row = india_post_row()
        parcel = Shipment.objects.create(
            order=self.order, tracking_number=AWB, provider=row
        )
        self.client.force_login(self.support)
        change_url = f"/admin/shipping/shipment/{parcel.pk}/change/"
        form = self.client.get(change_url)
        self.assertEqual(form.status_code, 200)
        self.assertContains(
            form, f'<option value="{row.pk}" selected>India Post</option>', html=True
        )
        res = self.client.post(
            change_url,
            {
                "tracking_number": AWB,
                "carrier": "",
                "provider": row.pk,
                "status": Shipment.Status.LABEL_CREATED,
                "estimated_delivery": "",
                "internal_note": "checked",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 302, getattr(res, "context", None))
        parcel.refresh_from_db()
        self.assertEqual(parcel.provider_id, row.pk)
        self.assertEqual(parcel.internal_note, "checked")

    def test_admin_status_move_appends_event_and_syncs_the_order(self):
        row = india_post_row()
        row.is_active = True
        row.save(update_fields=["is_active", "updated_at"])
        parcel = Shipment.objects.create(
            order=self.order, tracking_number=AWB, provider=row
        )
        ShipmentEvent.objects.create(
            shipment=parcel,
            from_status=None,
            to_status=Shipment.Status.LABEL_CREATED,
            actor=self.support,
        )
        OrderItem.objects.create(
            order=self.order,
            product_name="Rose Absolute",
            price=Decimal("499.00"),
            quantity=1,
            subtotal=Decimal("499.00"),
        )
        self.client.force_login(self.support)
        res = self.client.post(
            f"/admin/shipping/shipment/{parcel.pk}/change/",
            {
                "tracking_number": AWB,
                "carrier": "",
                "provider": row.pk,
                "status": Shipment.Status.DISPATCHED,
                "estimated_delivery": "",
                "internal_note": "",
                "_save": "Save",
            },
        )
        self.assertEqual(res.status_code, 302, getattr(res, "context", None))
        parcel.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(parcel.status, "dispatched")
        self.assertEqual(self.order.status, "shipped")
        tail = parcel.events.values_list("from_status", "to_status").last()
        self.assertEqual(tail, ("label_created", "dispatched"))


class IndiaPostScanFunnelTests(ApiTestCase):
    """Manual scans on India Post parcels, driven only via the funnel."""

    def setUp(self):
        self.buyer = self.make_user("ip-scan-buyer")
        self.product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        self.variant = ProductVariant.objects.get(product=self.product)
        row = india_post_row()
        row.is_active = True
        row.save(update_fields=["is_active", "updated_at"])
        self.provider = row

    def _order(
        self,
        number,
        *,
        status="shipped",
        payment_status="cod_pending",
        payment_method="cod",
    ):
        order = Order.objects.create(
            user=self.buyer,
            order_number=number,
            full_name="Cod Buyer",
            phone="9876500011",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status=status,
            payment_status=payment_status,
            payment_method=payment_method,
            total_amount=Decimal("1000.00"),
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            variant=self.variant,
            product_name=self.product.name,
            price=self.product.price,
            quantity=2,
            subtotal=self.product.price * 2,
        )
        return order

    def _shipment(self, order, tracking, status=Shipment.Status.IN_TRANSIT):
        return Shipment.objects.create(
            order=order,
            tracking_number=tracking,
            carrier="India Post",
            provider=self.provider,
            status=status,
            cod_amount=(order.total_amount if order.payment_method == "cod" else None),
        )

    def _decremented(self, order, quantity=2):
        self.variant.stock = 10 - quantity
        self.variant.save(update_fields=["stock"])
        StockMovement.objects.create(
            product=self.product,
            variant=self.variant,
            order=order,
            delta=-quantity,
            reason=StockMovement.Reason.SALE,
            stock_after=10 - quantity,
            note=f"Order #{order.pk}",
        )

    def test_a_stale_lower_rank_scan_never_moves_the_parcel_or_money(self):
        order = self._order("ORD-2026-IPF01")
        shipment = self._shipment(order, "IP-RANK-1")
        result = append_carrier_scan(shipment, CarrierScan(status="picked_up"))
        self.assertIsNone(result)
        shipment.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(shipment.status, "in_transit")
        self.assertEqual(shipment.events.count(), 0)
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertEqual(order.status, "shipped")

    def test_a_delivered_parcel_is_terminal_against_a_late_rto_scan(self):
        order = self._order(
            "ORD-2026-IPF02", status="delivered", payment_status="cod_collected"
        )
        shipment = self._shipment(order, "IP-TERM-1", status=Shipment.Status.DELIVERED)
        result = append_carrier_scan(shipment, CarrierScan(status="rto"))
        self.assertIsNone(result)
        shipment.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(shipment.status, "delivered")
        self.assertEqual(shipment.events.count(), 0)
        self.assertEqual(order.payment_status, "cod_collected")

    def test_delivered_scan_collects_cod_once_and_replay_is_a_noop(self):
        order = self._order("ORD-2026-IPF03")
        shipment = self._shipment(order, "IP-DEL-1", status=Shipment.Status.DISPATCHED)
        event = append_carrier_scan(shipment, CarrierScan(status="delivered"))
        self.assertIsNotNone(event)
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(shipment.status, "delivered")
        self.assertEqual(shipment.events.count(), 2)
        self.assertEqual(
            list(shipment.events.values_list("from_status", "to_status")),
            [("dispatched", "in_transit"), ("in_transit", "delivered")],
        )
        self.assertEqual(order.status, "delivered")
        self.assertEqual(order.payment_status, "cod_collected")
        self.assertEqual(self.variant.stock, 8)
        sale = StockMovement.objects.filter(
            order=order, reason=StockMovement.Reason.SALE, note="cod-sale:IP-DEL-1"
        )
        self.assertEqual(sale.count(), 1)
        self.assertEqual(sale.get().delta, -2)
        self.assertEqual(sale.get().stock_after, 8)

        replay = append_carrier_scan(shipment, CarrierScan(status="delivered"))
        self.assertIsNone(replay)
        order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_collected")
        self.assertEqual(shipment.events.count(), 2)
        self.assertEqual(self.variant.stock, 8)

    def test_rto_scan_refuses_cod_and_restocks_evidence_once(self):
        order = self._order("ORD-2026-IPF04")
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "IP-RTO-1")
        event = append_carrier_scan(shipment, CarrierScan(status="rto"))
        self.assertIsNotNone(event)
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(shipment.status, "exception")
        self.assertEqual(self.variant.stock, 10)
        moved = StockMovement.objects.filter(
            order=order, reason=StockMovement.Reason.RETURNED
        )
        self.assertEqual(moved.count(), 1)
        self.assertEqual(moved.get().delta, 2)
        self.assertEqual(moved.get().note, "cod-rto:IP-RTO-1")
        self.assertEqual(moved.get().stock_after, 10)
        # #238: a settling rto also marks the parcel terminal-returned.
        self.assertIn("RTO terminal (returned undelivered)", shipment.internal_note)

        replay = append_carrier_scan(shipment, CarrierScan(status="rto"))
        self.assertIsNone(replay)
        order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(self.variant.stock, 10)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            1,
        )

    def test_delivered_scan_after_rto_never_revives_the_parcel_or_money(self):
        # #238 terminal-for-RTO guard, through the same funnel on an
        # India Post parcel: delivered outranks exception by rank, so
        # only the terminal mark keeps the returned parcel returned.
        order = self._order("ORD-2026-IPF04B")
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "IP-RTO-TERM-1")
        append_carrier_scan(shipment, CarrierScan(status="rto"))
        result = append_carrier_scan(shipment, CarrierScan(status="delivered"))
        self.assertIsNone(result)
        shipment.refresh_from_db()
        order.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(shipment.status, "exception")
        self.assertEqual(shipment.events.count(), 1)
        self.assertEqual(order.status, "shipped")
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(self.variant.stock, 10)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            1,
        )

    def test_exception_then_rto_refuses_without_restocking_a_qc_parcel(self):
        order = self._order("ORD-2026-IPF05")
        self._decremented(order, quantity=2)
        shipment = self._shipment(order, "IP-QC-1")
        append_carrier_scan(shipment, CarrierScan(status="exception"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_pending")
        append_carrier_scan(shipment, CarrierScan(status="rto"))
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_refused")
        self.assertEqual(self.variant.stock, 8)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).count(),
            0,
        )
        self.assertIn(
            "QC hold (COD exception, no auto-restock)", shipment.internal_note
        )

    def test_a_cancelled_cod_order_never_collects_on_a_delivered_scan(self):
        order = self._order(
            "ORD-2026-IPF06", status="cancelled", payment_status="cod_pending"
        )
        shipment = self._shipment(order, "IP-CAN-1")
        append_carrier_scan(shipment, CarrierScan(status="delivered"))
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "delivered")
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.payment_status, "cod_pending")

    def test_a_prepaid_order_money_never_moves_on_a_delivered_scan(self):
        order = self._order(
            "ORD-2026-IPF07", payment_status="captured", payment_method="prepaid"
        )
        shipment = self._shipment(order, "IP-PRE-1")
        append_carrier_scan(shipment, CarrierScan(status="delivered"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.status, "delivered")
