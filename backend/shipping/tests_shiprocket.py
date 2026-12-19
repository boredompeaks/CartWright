"""F2 Shiprocket pins: scripted transport, literal oracles, zero network.

Every HTTP answer is a FakeTransport script entry; call counts and payload
subsets are asserted literally so a behaviour change cannot pass silently.
Default-off pins prove the pre-F2 checkout/booking world is untouched.
"""

from decimal import Decimal
from types import SimpleNamespace

import requests
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from orders.models import Order, OrderItem
from products.models import Product
from shipping import lifecycle
from shipping import views as shipping_views
from shipping.booking_hook import book_shipment_on_sale_committed
from shipping.checks import _shipping_adapter_check
from shipping.lifecycle import (
    book_shipment,
    cancel_shipment_booking,
)
from shipping.models import (
    Shipment,
    ShipmentEvent,
    ShippingMethod,
    ShippingProvider,
    ShippingRate,
)
from shipping.parcel import build_parcel
from shipping.provider import Parcel, UnknownCarrierStatus
from shipping.shiprocket import (
    ShippingProviderRefused,
    ShippingProviderUnavailable,
    ShiprocketAdapter,
    map_carrier_status,
    quote_cache_key,
    weight_slab_grams,
)
from shipping.tasks import poll_shipment_tracking

LOGIN_OK = (200, {"token": "tok-1", "expires_in": 864000})
LOGIN_OK_2 = (200, {"token": "tok-2", "expires_in": 864000})
SERVICEABLE = (
    200,
    {
        "data": {
            "available_courier_companies": [
                {
                    "courier_company_id": 1,
                    "freight_charge": 82.50,
                    "cod": 1,
                    "estimated_delivery_days": "3",
                },
                {
                    "courier_company_id": 2,
                    "freight_charge": 65.00,
                    "cod": 0,
                    "estimated_delivery_days": 5,
                },
                {"courier_company_id": 3, "freight_charge": "bad", "cod": 1},
            ]
        }
    },
)
UNSERVICEABLE = (200, {"data": {"available_courier_companies": []}})
LABEL_OK = (200, {"label_url": "https://labels.example/SR-AWB-1.pdf"})
PICKUP_OK = (200, {"status": "success"})

SR_SETTINGS = {
    "SHIPPING_PROVIDER_ADAPTERS": ["shipping.shiprocket.ShiprocketAdapter"],
    "SHIPROCKET_EMAIL": "api@example.com",
    "SHIPROCKET_PASSWORD": "secret",
    "SHIPROCKET_WEBHOOK_TOKEN": "whsec",
    "SHIPPING_PICKUP_ADDRESS": {"pincode": "400001"},
    "SHIPPING_PICKUP_NAME": "Warehouse",
}


class FakeTransport:
    """Scripted wire: pops one (status, body) per call, records every call."""

    def __init__(self, script=()):
        self.script = list(script)
        self.calls = []

    def request(self, method, url, headers=None, payload=None, timeout=None):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers or {}),
                "payload": payload,
                "timeout": timeout,
            }
        )
        if not self.script:
            raise AssertionError(f"unscripted transport call: {method} {url}")
        return self.script.pop(0)

    def count(self, needle):
        return sum(1 for call in self.calls if needle in call["url"])

    def last(self, needle):
        return [c for c in self.calls if needle in c["url"]][-1]


class BrokenCache:
    def get(self, key):
        raise RuntimeError("cache down")

    def set(self, key, value, ttl=None):
        raise RuntimeError("cache down")

    def delete(self, key):
        raise RuntimeError("cache down")


def make_adapter(transport, **kwargs):
    kwargs.setdefault("email", "api@example.com")
    kwargs.setdefault("password", "secret")
    kwargs.setdefault("webhook_token", "whsec")
    return ShiprocketAdapter(transport=transport, **kwargs)


def make_order(**overrides):
    number = overrides.get("order_number", "ORD-2026-009951")
    buyer, _ = User.objects.get_or_create(
        username=f"sr-{number.lower()}",
        defaults={"email": f"{number.lower()}@example.com"},
    )
    fields = {
        "user": buyer,
        "order_number": number,
        "full_name": "Ship Buyer",
        "phone": "9876500011",
        "address": "1 Rose Lane",
        "city": "Pune",
        "state": "Maharashtra",
        "pincode": "411001",
        "total_amount": Decimal("1048.99"),
        "status": "confirmed",
        # F3: the default row is a COD order, so its honest money state is
        # cod_pending - the only COD state the ship precondition admits.
        "payment_status": "cod_pending",
        "payment_method": "cod",
    }
    fields.update(overrides)
    return Order.objects.create(**fields)


def add_item(order, quantity=1, price="1048.99", name="Attar"):
    product = Product.objects.create(
        name=name, description="desc", price=Decimal(price), size=50, category="attar"
    )
    return OrderItem.objects.create(
        order=order,
        product=product,
        product_name=name,
        price=Decimal(price),
        quantity=quantity,
        subtotal=Decimal(price) * quantity,
    )


def sr_provider():
    return ShippingProvider.objects.create(
        code="shiprocket", name="Shiprocket", tracking_url_template=""
    )


class RequestsTransportTests(TestCase):
    def test_json_body_and_status_returned(self):
        from unittest import mock

        from shipping.shiprocket import RequestsTransport

        response = mock.Mock(status_code=200)
        response.json.return_value = {"ok": True}
        with mock.patch.object(requests, "request", return_value=response) as req:
            status, body = RequestsTransport().request(
                "POST",
                "https://x.example/y",
                headers={"Authorization": "Bearer t"},
                payload={"a": 1},
                timeout=3,
            )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})
        self.assertEqual(req.call_args.kwargs["timeout"], 3)
        self.assertEqual(req.call_args.args[0], "POST")
        self.assertEqual(req.call_args.args[1], "https://x.example/y")
        self.assertEqual(req.call_args.kwargs["headers"], {"Authorization": "Bearer t"})
        self.assertEqual(req.call_args.kwargs["json"], {"a": 1})

    def test_non_json_body_falls_back_to_text(self):
        from unittest import mock

        from shipping.shiprocket import RequestsTransport

        response = mock.Mock(status_code=502)
        response.json.side_effect = ValueError("no json")
        response.text = "bad gateway"
        with mock.patch.object(requests, "request", return_value=response):
            status, body = RequestsTransport().request("GET", "https://x.example/y")
        self.assertEqual((status, body), (502, "bad gateway"))

    def test_transport_error_raises_unavailable(self):
        from unittest import mock

        import requests

        from shipping.shiprocket import RequestsTransport

        with mock.patch.object(
            requests,
            "request",
            side_effect=requests.ConnectionError("down"),
        ):
            with self.assertRaises(ShippingProviderUnavailable):
                RequestsTransport().request("GET", "https://x.example/y")


class ResolvedWeightTests(TestCase):
    def _item(self, id, product_w, variant_w, qty=1):
        return SimpleNamespace(
            id=id,
            product=SimpleNamespace(weight_grams=product_w),
            variant=(
                SimpleNamespace(weight_grams=variant_w)
                if variant_w is not None
                else None
            ),
            quantity=qty,
        )

    def test_resolved_variant_wins_over_product(self):
        from shipping.parcel import resolved_lines_weight_grams

        items = [self._item(1, 300, None, qty=2)]
        resolved = {1: SimpleNamespace(weight_grams=200)}
        self.assertEqual(resolved_lines_weight_grams(items, resolved), 400)

    def test_unresolved_line_falls_back_to_own_variant(self):
        from shipping.parcel import resolved_lines_weight_grams

        items = [self._item(2, 300, 250, qty=2)]
        self.assertEqual(resolved_lines_weight_grams(items, {}), 500)
        self.assertEqual(resolved_lines_weight_grams(items, None), 500)

    def test_explicit_none_resolution_means_product_only(self):
        from shipping.parcel import resolved_lines_weight_grams

        items = [self._item(3, 300, 250)]
        self.assertEqual(resolved_lines_weight_grams(items, {3: None}), 300)


class CacheCleanTestCase(TestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()


class AuthTests(CacheCleanTestCase):
    def test_token_cached_second_call_makes_no_second_login(self):
        transport = FakeTransport([LOGIN_OK, SERVICEABLE, SERVICEABLE])
        adapter = make_adapter(transport)
        adapter.quote("411001", 500)
        # Different pincode -> second serviceability call, still one login.
        adapter.quote("411002", 500)
        self.assertEqual(transport.count("/auth/login"), 1)
        self.assertEqual(transport.count("/courier/serviceability/"), 2)
        self.assertEqual(cache.get("shiprocket:token"), "tok-1")

    def test_401_refreshes_token_and_retries_once(self):
        transport = FakeTransport(
            [LOGIN_OK, (401, {"message": "expired"}), LOGIN_OK_2, SERVICEABLE]
        )
        adapter = make_adapter(transport)
        result = adapter.quote("411001", 500)
        self.assertEqual(result.price, Decimal("65.00"))
        self.assertEqual(transport.count("/auth/login"), 2)
        self.assertEqual(
            transport.last("/courier/serviceability/")["headers"]["Authorization"],
            "Bearer tok-2",
        )

    def test_401_deletes_the_cached_token(self):
        deleted = []

        class SpyCache:
            def __init__(self):
                self.store = {}

            def get(self, key):
                return self.store.get(key)

            def set(self, key, value, ttl=None):
                self.store[key] = value

            def delete(self, key):
                deleted.append(key)
                self.store.pop(key, None)

        transport = FakeTransport([LOGIN_OK, (401, {}), LOGIN_OK_2, SERVICEABLE])
        adapter = make_adapter(transport, cache=SpyCache())
        adapter.quote("411001", 500)
        self.assertEqual(deleted, ["shiprocket:token"])

    def test_token_delete_failure_is_logged_with_traceback_and_retried(self):
        class DeleteFailsCache:
            def __init__(self):
                self.store = {}

            def get(self, key):
                return self.store.get(key)

            def set(self, key, value, ttl=None):
                self.store[key] = value

            def delete(self, key):
                raise RuntimeError("delete down")

        transport = FakeTransport([LOGIN_OK, (401, {}), LOGIN_OK_2, SERVICEABLE])
        adapter = make_adapter(transport, cache=DeleteFailsCache())
        with self.assertLogs("shipping.shiprocket", level="WARNING") as logs:
            result = adapter.quote("411001", 500)
        self.assertEqual(result.price, Decimal("65.00"))
        self.assertTrue(
            any("token cache delete failed" in r.message for r in logs.records)
        )
        self.assertTrue(any(r.exc_info for r in logs.records))

    def test_login_refused_raises_unavailable(self):
        transport = FakeTransport([(403, {"message": "bad creds"})])
        with self.assertRaises(ShippingProviderUnavailable):
            make_adapter(transport).quote("411001", 500)

    def test_http_base_url_override_is_refused_before_the_wire(self):
        transport = FakeTransport([])
        adapter = make_adapter(transport)
        with override_settings(SHIPROCKET_BASE_URL="http://insecure.example/v1"):
            with self.assertRaises(ShippingProviderUnavailable):
                adapter.quote("411001", 500)
        self.assertEqual(transport.calls, [])

    def test_missing_credentials_raise_before_any_call(self):
        transport = FakeTransport([])
        adapter = make_adapter(transport, email="", password="")
        with self.assertRaises(ShippingProviderUnavailable):
            adapter.quote("411001", 500)
        self.assertEqual(transport.calls, [])

    def test_broken_cache_never_breaks_the_call(self):
        transport = FakeTransport([LOGIN_OK, SERVICEABLE])
        adapter = make_adapter(transport, cache=BrokenCache())
        with self.assertLogs("shipping.shiprocket", level="WARNING"):
            result = adapter.quote("411001", 500)
        self.assertEqual(result.price, Decimal("65.00"))


class ServiceabilityAndQuoteTests(CacheCleanTestCase):
    def test_serviceability_mapping_literals(self):
        transport = FakeTransport([LOGIN_OK, SERVICEABLE])
        result = make_adapter(transport).check_serviceability("411001", 500)
        self.assertTrue(result.serviceable)
        self.assertTrue(result.cod_available)
        self.assertEqual(result.eta_days, 3)

    def test_unserviceable_pincode(self):
        # Unsuccessful quotes are never cached: the quote re-fetches.
        transport = FakeTransport([LOGIN_OK, UNSERVICEABLE, UNSERVICEABLE])
        adapter = make_adapter(transport)
        result = adapter.check_serviceability("999999", 500)
        self.assertFalse(result.serviceable)
        self.assertFalse(result.cod_available)
        with self.assertRaises(ShippingProviderUnavailable):
            adapter.quote("999999", 500)

    def test_cod_quote_never_prices_off_a_prepaid_only_courier(self):
        # Auditor probe fixture: cheapest overall is 65.00 (cod=0); the COD
        # quote must take the 82.50 cod-capable courier with ITS eta (3).
        transport = FakeTransport([LOGIN_OK, SERVICEABLE])
        result = make_adapter(transport).quote("411001", 500, cod=True)
        self.assertEqual(result.price, Decimal("82.50"))
        self.assertEqual(result.eta_days, 3)

    def test_cod_quote_unavailable_when_no_courier_takes_cod(self):
        no_cod = (
            200,
            {
                "data": {
                    "available_courier_companies": [
                        {"freight_charge": 10, "cod": 0, "estimated_delivery_days": 2}
                    ]
                }
            },
        )
        transport = FakeTransport([LOGIN_OK, no_cod, no_cod])
        adapter = make_adapter(transport)
        # COD requested: no cod-capable courier -> unserviceable for COD.
        result = adapter.check_serviceability("411001", 500, cod=True)
        self.assertFalse(result.serviceable)
        self.assertFalse(result.cod_available)
        self.assertIsNone(result.eta_days)
        with self.assertRaises(ShippingProviderUnavailable):
            adapter.quote("411001", 500, cod=True)
        # Prepaid on the same wire still prices the only courier.
        self.assertEqual(adapter.quote("411001", 500).price, Decimal("10.00"))

    def test_cod_serviceability_eta_comes_from_cod_couriers_only(self):
        body = (
            200,
            {
                "data": {
                    "available_courier_companies": [
                        {"freight_charge": 50, "cod": 0, "estimated_delivery_days": 2},
                        {"freight_charge": 90, "cod": 1, "estimated_delivery_days": 6},
                    ]
                }
            },
        )
        transport = FakeTransport([LOGIN_OK, body, body])
        adapter = make_adapter(transport)
        self.assertEqual(
            adapter.check_serviceability("411001", 500, cod=True).eta_days, 6
        )
        self.assertEqual(adapter.check_serviceability("411001", 500).eta_days, 2)

    def test_quote_is_cheapest_courier_with_its_eta(self):
        transport = FakeTransport([LOGIN_OK, SERVICEABLE])
        result = make_adapter(transport).quote("411001", 500)
        self.assertEqual(result.price, Decimal("65.00"))
        self.assertEqual(result.eta_days, 5)
        self.assertEqual(result.currency, "INR")

    def test_cod_flag_reaches_the_wire(self):
        transport = FakeTransport([LOGIN_OK, SERVICEABLE])
        with override_settings(SHIPPING_PICKUP_ADDRESS={"pincode": "400001"}):
            make_adapter(transport).quote("411001", 500, cod=True)
        self.assertIn("cod=1", transport.last("/courier/serviceability/")["url"])
        self.assertIn(
            "pickup_postcode=400001",
            transport.last("/courier/serviceability/")["url"],
        )
        # The destination pincode must reach the wire on BOTH entry points
        # (auditor mutant: postal_code=None passed all serial tests).
        self.assertIn(
            "delivery_postcode=411001",
            transport.last("/courier/serviceability/")["url"],
        )

    def test_delivery_postcode_on_serviceability_path(self):
        transport = FakeTransport([LOGIN_OK, SERVICEABLE])
        make_adapter(transport).check_serviceability("411001", 500)
        self.assertIn(
            "delivery_postcode=411001",
            transport.last("/courier/serviceability/")["url"],
        )

    def test_weight_slab_literals(self):
        self.assertEqual(weight_slab_grams(0), 0)
        self.assertEqual(weight_slab_grams(1), 500)
        self.assertEqual(weight_slab_grams(500), 500)
        self.assertEqual(weight_slab_grams(501), 1000)
        self.assertEqual(weight_slab_grams(1100), 1500)

    def test_cache_hit_same_slab_one_fetch_different_slab_refetch(self):
        transport = FakeTransport([LOGIN_OK, SERVICEABLE, SERVICEABLE])
        adapter = make_adapter(transport)
        adapter.quote("411001", 600)
        adapter.quote("411001", 900)  # same 1000g slab
        self.assertEqual(transport.count("/courier/serviceability/"), 1)
        adapter.quote("411001", 1100)  # 1500g slab
        self.assertEqual(transport.count("/courier/serviceability/"), 2)

    def test_top_level_courier_list_and_eta_absent(self):
        body = (
            200,
            {
                "available_courier_companies": [
                    {"freight_charge": "10.00", "cod": 0},
                ]
            },
        )
        transport = FakeTransport([LOGIN_OK, body])
        adapter = make_adapter(transport)
        result = adapter.check_serviceability("411001", 500)
        self.assertTrue(result.serviceable)
        self.assertFalse(result.cod_available)
        self.assertIsNone(result.eta_days)

    def test_login_without_expires_in_still_caches(self):
        transport = FakeTransport([(200, {"token": "tok-x"}), SERVICEABLE])
        make_adapter(transport).quote("411001", 500)
        self.assertEqual(cache.get("shiprocket:token"), "tok-x")

    def test_generate_pickup_standalone(self):
        transport = FakeTransport([LOGIN_OK, PICKUP_OK])
        self.assertTrue(make_adapter(transport).generate_pickup(5511))
        self.assertEqual(
            transport.last("/courier/generate/pickup")["payload"],
            {"shipment_id": 5511},
        )

    def test_cache_key_shape(self):
        key = quote_cache_key("411001", 600, cod=True)
        self.assertTrue(key.startswith("shiprocket:quote:"))
        self.assertEqual(key, quote_cache_key("411001", 1000, cod=True))
        self.assertNotEqual(key, quote_cache_key("411001", 600, cod=False))


class BookingTests(CacheCleanTestCase):
    def _cod_order(self):
        order = make_order()
        add_item(order)
        return order

    def test_book_payload_literals_and_record(self):
        order = self._cod_order()
        transport = FakeTransport(
            [
                LOGIN_OK,
                (200, {"order_id": 9911, "shipment_id": 5511}),
                (200, {"awb_code": "SR-AWB-1"}),
                LABEL_OK,
                PICKUP_OK,
            ]
        )
        with override_settings(
            SHIPPING_PICKUP_ADDRESS={"pincode": "400001"},
            SHIPPING_PICKUP_NAME="Warehouse",
        ):
            record = make_adapter(transport).book_shipment(
                order=order, parcel=build_parcel(order)
            )
        self.assertEqual(record.awb, "SR-AWB-1")
        self.assertEqual(record.provider_order_id, "9911")
        self.assertEqual(record.label_url, "https://labels.example/SR-AWB-1.pdf")
        payload = transport.last("/orders/create/adhoc")["payload"]
        self.assertEqual(payload["order_id"], f"shiprocket-{order.pk}")
        self.assertEqual(payload["payment_method"], "COD")
        self.assertEqual(payload["collectable_amount"], 1048.99)
        self.assertEqual(payload["sub_total"], 1048.99)
        self.assertEqual(payload["weight"], 0.5)
        self.assertEqual(payload["pickup_location"], "Warehouse")
        self.assertEqual(payload["billing_pincode"], "411001")
        assign = transport.last("/courier/assign/awb")["payload"]
        self.assertEqual(assign, {"shipment_id": 5511})
        pickup = transport.last("/courier/generate/pickup")["payload"]
        self.assertEqual(pickup, {"shipment_id": 5511})

    def test_prepaid_payload_has_no_collectable(self):
        order = make_order(payment_method="prepaid")
        add_item(order)
        transport = FakeTransport(
            [
                LOGIN_OK,
                (200, {"order_id": 9912, "shipment_id": 5512, "awb_code": "SR-2"}),
                (200, {"label_url": "https://labels.example/SR-2.pdf"}),
                PICKUP_OK,
            ]
        )
        record = make_adapter(transport).book_shipment(
            order=order, parcel=build_parcel(order)
        )
        payload = transport.last("/orders/create/adhoc")["payload"]
        self.assertEqual(payload["payment_method"], "Prepaid")
        self.assertNotIn("collectable_amount", payload)
        self.assertEqual(record.awb, "SR-2")

    def test_label_failure_keeps_booking_without_label(self):
        order = self._cod_order()
        transport = FakeTransport(
            [
                LOGIN_OK,
                (200, {"order_id": 9913, "shipment_id": 5513, "awb_code": "SR-3"}),
                (500, {"message": "label down"}),
                PICKUP_OK,
            ]
        )
        with self.assertLogs("shipping.shiprocket", level="WARNING"):
            record = make_adapter(transport).book_shipment(
                order=order, parcel=build_parcel(order)
            )
        self.assertEqual(record.awb, "SR-3")
        self.assertIsNone(record.label_url)

    def test_pickup_failure_never_rolls_back_booking(self):
        order = self._cod_order()
        transport = FakeTransport(
            [
                LOGIN_OK,
                (200, {"order_id": 9914, "shipment_id": 5514, "awb_code": "SR-4"}),
                (200, {"label_url": "https://labels.example/SR-4.pdf"}),
                (500, {"message": "pickup down"}),
            ]
        )
        with self.assertLogs("shipping.shiprocket", level="WARNING"):
            record = make_adapter(transport).book_shipment(
                order=order, parcel=build_parcel(order)
            )
        self.assertEqual(record.awb, "SR-4")

    def test_create_refusal_and_outage_map_to_core_exceptions(self):
        order = self._cod_order()
        refused = FakeTransport([LOGIN_OK, (422, {"message": "bad pin"})])
        with self.assertRaises(ShippingProviderRefused):
            make_adapter(refused).book_shipment(order=order, parcel=build_parcel(order))
        down = FakeTransport([LOGIN_OK, (503, {"message": "down"})])
        with self.assertRaises(ShippingProviderUnavailable):
            make_adapter(down).book_shipment(order=order, parcel=build_parcel(order))

    def test_assign_awb_refusal_maps_to_refused(self):
        # task: PR215-delta2 -- the assign helper alone maps 422 to Refused;
        # book_shipment post-create re-labels it ambiguous (next test).
        transport = FakeTransport([LOGIN_OK, (422, {"message": "no courier"})])
        with self.assertRaises(ShippingProviderRefused):
            make_adapter(transport)._assign_awb(5516)

    def test_assign_failure_after_create_is_ambiguous_with_carrier_ids(self):
        # task: PR215-delta2 -- create already succeeded, so any assign
        # failure (500 or 422) may leave a carrier order: never release.
        order = self._cod_order()
        for status in (500, 422):
            cache.clear()
            transport = FakeTransport(
                [
                    LOGIN_OK,
                    (200, {"order_id": 7003, "shipment_id": 7103}),
                    (status, {"message": "assign failed"}),
                ]
            )
            with self.assertRaises(ShippingProviderUnavailable) as caught:
                make_adapter(transport).book_shipment(
                    order=order, parcel=build_parcel(order)
                )
            self.assertTrue(caught.exception.ambiguous)
            self.assertIn("7003", str(caught.exception))
            self.assertIn("7103", str(caught.exception))

    def test_cod_mismatch_refused_before_the_wire(self):
        order = self._cod_order()
        transport = FakeTransport([])
        bad = Parcel(
            weight_grams=500,
            dimensions_cm=(30, 20, 10),
            cod_amount=Decimal("1.00"),
        )
        from shipping.provider import CodAmountMismatch

        with self.assertRaises(CodAmountMismatch):
            make_adapter(transport).book_shipment(order=order, parcel=bad)
        self.assertEqual(transport.calls, [])

    def test_booking_files_shipment_through_lifecycle(self):
        sr_provider()
        order = self._cod_order()
        transport = FakeTransport(
            [
                LOGIN_OK,
                (200, {"order_id": 9915, "shipment_id": 5515, "awb_code": "SR-5"}),
                (200, {"label_url": "https://labels.example/SR-5.pdf"}),
                PICKUP_OK,
            ]
        )
        shipment = book_shipment(order, make_adapter(transport))
        self.assertEqual(shipment.tracking_number, "SR-5")
        self.assertEqual(shipment.provider_order_id, "9915")
        self.assertEqual(shipment.label_url, "https://labels.example/SR-5.pdf")
        self.assertEqual(shipment.cod_amount, Decimal("1048.99"))
        self.assertEqual(shipment.status, "label_created")


class TrackingMappingTests(CacheCleanTestCase):
    def _tracking_body(self, activities):
        return (200, {"tracking_data": {"shipment_track_activities": activities}})

    def test_every_core_status_maps_and_order_is_chronological(self):
        activities = [
            {
                "date": "2026-01-06 10:00:00",
                "sr-status-label": "EXCEPTION",
                "location": "Hub",
            },
            {
                "date": "2026-01-05 10:00:00",
                "sr-status-label": "RTO DELIVERED",
                "location": "Hub",
            },
            {
                "date": "2026-01-04 10:00:00",
                "sr-status-label": "DELIVERED",
                "location": "Hub",
            },
            {
                "date": "2026-01-03 10:00:00",
                "sr-status-label": "OUT FOR DELIVERY",
                "location": "Hub",
            },
            {
                "date": "2026-01-02 10:00:00",
                "sr-status-label": "IN TRANSIT",
                "location": "Hub",
            },
            {
                "date": "2026-01-01 10:00:00",
                "sr-status-label": "PICKED UP",
                "location": "Hub",
            },
        ]
        transport = FakeTransport([LOGIN_OK, self._tracking_body(activities)])
        scans = make_adapter(transport).fetch_tracking("SR-AWB-1")
        self.assertEqual(
            [scan.status for scan in scans],
            [
                "picked_up",
                "in_transit",
                "out_for_delivery",
                "delivered",
                "rto",
                "exception",
            ],
        )
        self.assertEqual(scans[0].occurred_at.day, 1)

    def test_status_code_fallback_and_rto_prefix(self):
        self.assertEqual(map_carrier_status(None, "17"), "out_for_delivery")
        # task #237 (Devin): in-flight returns are non-settling in_transit
        # like Delhivery's; only completed returns are core `rto`.
        self.assertEqual(map_carrier_status("RTO IN TRANSIT"), "in_transit")
        self.assertEqual(map_carrier_status("RTO INITIATED"), "in_transit")
        self.assertEqual(map_carrier_status("RTO DELIVERED"), "rto")
        self.assertEqual(map_carrier_status("RETURNED"), "rto")
        self.assertEqual(map_carrier_status("RTO"), "rto")
        self.assertEqual(map_carrier_status(" delivered "), "delivered")

    def test_non_dict_activity_skipped_and_code_fallback(self):
        body = self._tracking_body(
            [
                "junk",
                {
                    "date": "2026-01-01 10:00:00",
                    "activity": "Out for delivery",
                    "sr-status": "17",
                    "location": "Hub",
                },
            ]
        )
        transport = FakeTransport([LOGIN_OK, body])
        scans = make_adapter(transport).fetch_tracking("SR-AWB-1")
        self.assertEqual([scan.status for scan in scans], ["out_for_delivery"])

    def test_unknown_status_raises_never_guessed(self):
        activities = [
            {
                "date": "2026-01-01 10:00:00",
                "sr-status-label": "TELEPORTED",
                "sr-status": "NA",
            }
        ]
        transport = FakeTransport([LOGIN_OK, self._tracking_body(activities)])
        with self.assertRaises(UnknownCarrierStatus):
            make_adapter(transport).fetch_tracking("SR-AWB-1")
        with self.assertRaises(UnknownCarrierStatus):
            map_carrier_status("TELEPORTED", "NA")


class WebhookAdapterTests(CacheCleanTestCase):
    def test_verify_is_header_token_compare_failing_closed(self):
        adapter = make_adapter(FakeTransport([]))
        self.assertTrue(adapter.verify_webhook_signature(b"{}", {"X-API-KEY": "whsec"}))
        self.assertFalse(adapter.verify_webhook_signature(b"{}", {"x-api-key": "nope"}))
        self.assertFalse(adapter.verify_webhook_signature(b"{}", {}))
        unconfigured = make_adapter(FakeTransport([]), webhook_token="")
        self.assertFalse(
            unconfigured.verify_webhook_signature(b"{}", {"x-api-key": "whsec"})
        )

    def test_parse_webhook_verified_sample_shape(self):
        adapter = make_adapter(FakeTransport([]))
        event = adapter.parse_webhook(
            {
                "awb": "19041424751540",
                "current_status": "IN TRANSIT",
                "current_timestamp": "23 05 2023 11:43:52",
                "scans": [],
            }
        )
        self.assertEqual(event.awb, "19041424751540")
        self.assertEqual(event.status, "in_transit")
        self.assertEqual(event.occurred_at.day, 23)
        self.assertEqual(event.occurred_at.hour, 11)
        self.assertEqual(event.scan.status, "in_transit")

    def test_parse_webhook_rejects_non_object(self):
        adapter = make_adapter(FakeTransport([]))
        with self.assertRaises(ShippingProviderRefused):
            adapter.parse_webhook(["not", "a", "dict"])


class WebhookEndpointTests(CacheCleanTestCase):
    URL = "/api/v1/store/shipping/webhooks/shiprocket/"

    def setUp(self):
        super().setUp()
        self.provider = sr_provider()
        self.order = make_order()
        add_item(self.order)
        self.shipment = Shipment.objects.create(
            order=self.order,
            tracking_number="SR-AWB-9",
            provider=self.provider,
            status="dispatched",
        )
        self.client = APIClient()

    def _post(self, payload, token="whsec"):
        return self.client.post(
            self.URL,
            data=payload,
            format="json",
            HTTP_X_API_KEY=token,
        )

    def _enabled(self, transport):
        return override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport)

    def test_valid_webhook_records_scan_and_syncs_order(self):
        with self._enabled(FakeTransport([])):
            response = self._post(
                {
                    "awb": "SR-AWB-9",
                    "current_status": "IN TRANSIT",
                    "current_timestamp": "23 05 2023 11:43:52",
                }
            )
        self.assertEqual(response.status_code, 200)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "in_transit")
        self.assertEqual(
            ShipmentEvent.objects.filter(shipment=self.shipment).count(), 1
        )
        # Literal trail pin (auditor mutant: dropping to_status=target
        # silently corrupts the trail with the CharField "" default).
        event = ShipmentEvent.objects.get(shipment=self.shipment)
        self.assertEqual(event.from_status, "dispatched")
        self.assertEqual(event.to_status, "in_transit")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "shipped")

    def test_delivered_first_scan_steps_order_through_shipped(self):
        # Devin delta: the machine refuses confirmed -> delivered direct,
        # so a first-recorded delivered scan must step through shipped
        # instead of stranding a delivered parcel on a confirmed order.
        with self._enabled(FakeTransport([])):
            response = self._post(
                {
                    "awb": "SR-AWB-9",
                    "current_status": "DELIVERED",
                    "current_timestamp": "23 05 2023 11:43:52",
                }
            )
        self.assertEqual(response.status_code, 200)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "delivered")
        trail = list(
            ShipmentEvent.objects.filter(shipment=self.shipment).values_list(
                "from_status", "to_status"
            )
        )
        self.assertEqual(
            trail,
            [
                ("dispatched", "in_transit"),
                ("in_transit", "delivered"),
            ],
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "delivered")

    def test_replay_webhook_appends_no_second_event(self):
        payload = {
            "awb": "SR-AWB-9",
            "current_status": "IN TRANSIT",
            "current_timestamp": "23 05 2023 11:43:52",
        }
        with self._enabled(FakeTransport([])):
            self.assertEqual(self._post(payload).status_code, 200)
            self.assertEqual(self._post(payload).status_code, 200)
        self.assertEqual(
            ShipmentEvent.objects.filter(shipment=self.shipment).count(), 1
        )

    def test_bad_signature_403_and_no_writes(self):
        with self._enabled(FakeTransport([])):
            response = self._post(
                {"awb": "SR-AWB-9", "current_status": "IN TRANSIT"}, token="wrong"
            )
        self.assertEqual(response.status_code, 403)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "dispatched")
        self.assertEqual(
            ShipmentEvent.objects.filter(shipment=self.shipment).count(), 0
        )

    def test_unknown_awb_404_and_nothing_created(self):
        with self._enabled(FakeTransport([])):
            response = self._post({"awb": "SR-UNKNOWN", "current_status": "IN TRANSIT"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            Shipment.objects.filter(tracking_number="SR-UNKNOWN").count(), 0
        )

    def test_view_passes_raw_body_then_headers_to_verify(self):
        from unittest import mock

        from shipping.shiprocket import ShiprocketAdapter

        seen = {}
        real_adapter = ShiprocketAdapter(webhook_token="whsec")

        def spy(raw_body, headers):
            seen["raw_body"] = raw_body
            seen["headers"] = dict(headers)
            return real_adapter.verify_webhook_signature(raw_body, headers)

        spy_adapter = mock.Mock(
            verify_webhook_signature=spy,
            parse_webhook=real_adapter.parse_webhook,
        )
        with override_settings(**SR_SETTINGS):
            with mock.patch.object(
                shipping_views, "get_adapter_for_code", return_value=spy_adapter
            ):
                response = self._post(
                    {"awb": "SR-AWB-9", "current_status": "IN TRANSIT"}
                )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"SR-AWB-9", seen["raw_body"])
        self.assertEqual(seen["headers"].get("X-Api-Key"), "whsec")

    def test_malformed_json_body_400_and_zero_writes(self):
        with self._enabled(FakeTransport([])):
            response = self.client.post(
                self.URL,
                data="{not json",
                content_type="application/json",
                HTTP_X_API_KEY="whsec",
            )
        self.assertEqual(response.status_code, 400)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "dispatched")
        self.assertEqual(
            ShipmentEvent.objects.filter(shipment=self.shipment).count(), 0
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "confirmed")

    def test_unknown_status_label_400_and_zero_writes(self):
        with self._enabled(FakeTransport([])):
            response = self._post(
                {
                    "awb": "SR-AWB-9",
                    "current_status": "TELEPORTED",
                    "current_timestamp": "23 05 2023 11:43:52",
                }
            )
        self.assertEqual(response.status_code, 400)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "dispatched")
        self.assertEqual(
            ShipmentEvent.objects.filter(shipment=self.shipment).count(), 0
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "confirmed")

    def test_awb_under_another_provider_answers_404(self):
        other = ShippingProvider.objects.create(
            code="othercarrier", name="Other", tracking_url_template=""
        )
        foreign = Shipment.objects.create(
            order=self.order,
            tracking_number="SR-FOREIGN",
            provider=other,
            status="dispatched",
        )
        with self._enabled(FakeTransport([])):
            response = self._post({"awb": "SR-FOREIGN", "current_status": "IN TRANSIT"})
        self.assertEqual(response.status_code, 404)
        foreign.refresh_from_db()
        self.assertEqual(foreign.status, "dispatched")
        self.assertEqual(ShipmentEvent.objects.filter(shipment=foreign).count(), 0)

    def test_disabled_adapter_answers_404(self):
        with override_settings(SHIPPING_PROVIDER_ADAPTERS=[]):
            response = self._post({"awb": "SR-AWB-9", "current_status": "IN TRANSIT"})
        self.assertEqual(response.status_code, 404)


class PollTaskTests(CacheCleanTestCase):
    def _tracking(self, label, day):
        return (
            200,
            {
                "tracking_data": {
                    "shipment_track_activities": [
                        {
                            "date": f"2026-01-0{day} 10:00:00",
                            "sr-status-label": label,
                            "location": "Hub",
                        }
                    ]
                }
            },
        )

    def test_poll_skips_terminal_and_unenabled_syncs_rest(self):
        provider = sr_provider()
        order = make_order()
        add_item(order)
        delivered = Shipment.objects.create(
            order=order,
            tracking_number="SR-DONE",
            provider=provider,
            status="delivered",
        )
        live = Shipment.objects.create(
            order=order,
            tracking_number="SR-LIVE",
            provider=provider,
            status="dispatched",
        )
        manual = Shipment.objects.create(
            order=order, tracking_number="MANUAL-1", status="label_created"
        )
        transport = FakeTransport([LOGIN_OK, self._tracking("IN TRANSIT", 2)])
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            appended = poll_shipment_tracking()
        self.assertEqual(appended, 1)
        self.assertEqual(transport.count("/courier/track/awb/"), 1)
        live.refresh_from_db()
        self.assertEqual(live.status, "in_transit")
        delivered.refresh_from_db()
        self.assertEqual(delivered.status, "delivered")
        manual.refresh_from_db()
        self.assertEqual(manual.status, "label_created")

    def test_poll_skips_unbooked_intent_shipments(self):
        provider = sr_provider()
        order = make_order()
        add_item(order)
        ref = f"shiprocket-{order.pk}"
        Shipment.objects.create(
            order=order,
            tracking_number=ref,
            provider=provider,
            provider_order_id=ref,
            internal_note="booking queued",
            status="label_created",
        )
        transport = FakeTransport([])
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            self.assertEqual(poll_shipment_tracking(), 0)
        self.assertEqual(transport.calls, [])

    def test_poll_without_adapters_is_noop(self):
        transport = FakeTransport([])
        with override_settings(
            SHIPPING_PROVIDER_ADAPTERS=[], SHIPROCKET_TRANSPORT=transport
        ):
            self.assertEqual(poll_shipment_tracking(), 0)
        self.assertEqual(transport.calls, [])


class CancelHelperTests(CacheCleanTestCase):
    def test_cancel_booking_through_enabled_adapter(self):
        provider = sr_provider()
        order = make_order()
        add_item(order)
        shipment = Shipment.objects.create(
            order=order, tracking_number="SR-CXL", provider=provider
        )
        transport = FakeTransport([LOGIN_OK, (200, {"status": "success"})])
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            self.assertTrue(cancel_shipment_booking(shipment))
        payload = transport.last("/orders/cancel/shipment/awbs")["payload"]
        self.assertEqual(payload, {"awb": ["SR-CXL"]})

    def test_cancel_intent_makes_no_carrier_call(self):
        provider = sr_provider()
        order = make_order()
        add_item(order)
        ref = f"shiprocket-{order.pk}"
        intent = Shipment.objects.create(
            order=order,
            tracking_number=ref,
            provider=provider,
            provider_order_id=ref,
            internal_note="booking queued",
        )
        transport = FakeTransport([])
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            with self.assertLogs("shipping.lifecycle", level="WARNING"):
                self.assertFalse(cancel_shipment_booking(intent))
        self.assertEqual(transport.calls, [])

    def test_cancel_result_is_coerced_to_bool(self):
        provider = ShippingProvider.objects.create(
            code="oneadapter", name="One", tracking_url_template=""
        )
        order = make_order(order_number="ORD-2026-009970")
        add_item(order)
        shipment = Shipment.objects.create(
            order=order, tracking_number="SR-ONE", provider=provider
        )
        with override_settings(
            SHIPPING_PROVIDER_ADAPTERS=["shipping.tests_shiprocket.OneCancelAdapter"]
        ):
            self.assertIs(cancel_shipment_booking(shipment), True)

    def test_cancel_without_adapter_is_false(self):
        order = make_order()
        add_item(order)
        shipment = Shipment.objects.create(order=order, tracking_number="SR-CXL-2")
        with override_settings(SHIPPING_PROVIDER_ADAPTERS=[]):
            self.assertFalse(cancel_shipment_booking(shipment))

    def test_cancel_outage_is_false_not_raised(self):
        provider = sr_provider()
        order = make_order()
        add_item(order)
        shipment = Shipment.objects.create(
            order=order, tracking_number="SR-CXL-3", provider=provider
        )
        transport = FakeTransport([LOGIN_OK, (500, {"message": "down"})])
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            with self.assertLogs("shipping.lifecycle", level="ERROR"):
                self.assertFalse(cancel_shipment_booking(shipment))


class CheckoutHybridTests(CacheCleanTestCase):
    def setUp(self):
        super().setUp()

        sr_provider()
        method = ShippingMethod.objects.create(code="standard", name="Standard")
        ShippingRate.objects.create(
            method=method, amount=Decimal("99.00"), postal_code_prefix="41"
        )
        self.items = [
            SimpleNamespace(
                product=SimpleNamespace(free_shipping=False, weight_grams=600),
                variant=None,
                quantity=1,
            )
        ]

    def _price(self, transport=None, **overrides):
        from orders.views.checkout import _price_delivery

        settings_kwargs = dict(overrides)
        if transport is not None:
            settings_kwargs["SHIPROCKET_TRANSPORT"] = transport
        with override_settings(**settings_kwargs):
            return _price_delivery(
                None,
                {"state": "Maharashtra", "pincode": "411001"},
                self.items,
                None,
                Decimal("500.00"),
            )

    def test_disabled_by_default_static_amount_unchanged(self):
        _quote, amount, _mid, _code, total = self._price(SHIPPING_PROVIDER_ADAPTERS=[])
        self.assertEqual(amount, Decimal("99.00"))
        self.assertEqual(total, Decimal("599.00"))

    def test_adapter_serviceable_charges_adapter_quote(self):
        transport = FakeTransport([LOGIN_OK, SERVICEABLE])
        _quote, amount, _mid, _code, total = self._price(transport, **SR_SETTINGS)
        self.assertEqual(amount, Decimal("65.00"))
        self.assertEqual(total, Decimal("565.00"))
        # The checkout body's pincode must reach the carrier wire
        # (auditor mutant: postal_code=None priced the wrong destination).
        self.assertIn(
            "delivery_postcode=411001",
            transport.last("/courier/serviceability/")["url"],
        )

    def test_client_sent_cod_selects_cod_pricing_via_validated_method(self):
        # F3 supersedes the F2 premise (creation mints prepaid): checkout
        # now mints COD orders, and the adapter quote's cod flag is derived
        # server-side from the VALIDATED payment_method
        # (_requested_payment_method in _resolve_adapter_amount), never a
        # raw client flag. The COD snapshot must price off the cod-capable
        # courier (82.50, wire cod=1), and the final total snapshots it.
        from orders.views.checkout import _price_delivery

        transport = FakeTransport([LOGIN_OK, SERVICEABLE])
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            _quote, amount, _mid, _code, total = _price_delivery(
                None,
                {
                    "state": "Maharashtra",
                    "pincode": "411001",
                    "payment_method": "COD",
                },
                self.items,
                None,
                Decimal("500.00"),
            )
        self.assertEqual(amount, Decimal("82.50"))
        self.assertEqual(total, Decimal("582.50"))
        self.assertIn("cod=1", transport.last("/courier/serviceability/")["url"])

    def test_resolved_variant_weight_is_the_quoted_weight(self):
        # Legacy product-only cart row: checkout resolves the variant for
        # the order snapshot; the quote must price THAT variant's weight.
        from orders.views.checkout import _price_delivery

        transport = FakeTransport([LOGIN_OK, SERVICEABLE])
        item = SimpleNamespace(
            id=77,
            product=SimpleNamespace(free_shipping=False, weight_grams=300),
            variant=None,
            quantity=2,
        )
        resolved = SimpleNamespace(weight_grams=200)
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            _price_delivery(
                None,
                {"state": "Maharashtra", "pincode": "411001"},
                [item],
                None,
                Decimal("500.00"),
                line_variants={77: resolved},
            )
        url = transport.last("/courier/serviceability/")["url"]
        self.assertIn("weight=0.4", url)

    def test_variant_fallback_when_line_unresolved(self):
        # line_variants without this line's id: the cart item's own
        # variant is the weight source (the .get default).
        from orders.views.checkout import _price_delivery

        transport = FakeTransport([LOGIN_OK, SERVICEABLE])
        item = SimpleNamespace(
            id=88,
            product=SimpleNamespace(free_shipping=False, weight_grams=300),
            variant=SimpleNamespace(weight_grams=250),
            quantity=2,
        )
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            _price_delivery(
                None,
                {"state": "Maharashtra", "pincode": "411001"},
                [item],
                None,
                Decimal("500.00"),
                line_variants={999: SimpleNamespace(weight_grams=1)},
            )
        url = transport.last("/courier/serviceability/")["url"]
        self.assertIn("weight=0.5", url)

    def test_adapter_down_falls_back_to_static(self):
        transport = FakeTransport([(500, {"message": "down"})])
        with self.assertLogs("shipping.pricing", level="WARNING"):
            _quote, amount, _mid, _code, total = self._price(transport, **SR_SETTINGS)
        self.assertEqual(amount, Decimal("99.00"))
        self.assertEqual(total, Decimal("599.00"))

    def test_adapter_unserviceable_falls_back_to_static(self):
        transport = FakeTransport([LOGIN_OK, UNSERVICEABLE])
        _quote, amount, _mid, _code, _total = self._price(transport, **SR_SETTINGS)
        self.assertEqual(amount, Decimal("99.00"))

    def test_free_threshold_zero_wins_even_when_adapter_could_charge(self):
        transport = FakeTransport([LOGIN_OK, SERVICEABLE])
        _quote, amount, _mid, _code, total = self._price(
            transport,
            **{**SR_SETTINGS, "SHIPPING_FREE_THRESHOLD": Decimal("500.00")},
        )
        self.assertEqual(amount, Decimal("0.00"))
        self.assertEqual(total, Decimal("500.00"))
        self.assertEqual(transport.calls, [])

    def test_free_threshold_zero_wins_and_wire_untouched(self):
        transport = FakeTransport([])
        _quote, amount, _mid, _code, total = self._price(
            transport,
            **{**SR_SETTINGS, "SHIPPING_FREE_THRESHOLD": Decimal("500.00")},
        )
        self.assertEqual(amount, Decimal("0.00"))
        self.assertEqual(total, Decimal("500.00"))
        self.assertEqual(transport.calls, [])


class GarbagePriceAdapter:
    """Misbehaving adapter: serviceable, but its quote price is unquantizable."""

    code = "garbage"

    def check_serviceability(self, pincode, weight_grams, cod=False):
        from shipping.provider import ServiceabilityResult

        return ServiceabilityResult(serviceable=True, cod_available=True, eta_days=1)

    def quote(self, pincode, weight_grams, cod=False):
        from shipping.provider import QuoteResult

        return QuoteResult(price=Decimal("NaN"), currency="INR", eta_days=1)


class OneCancelAdapter:
    """Cancel returns a truthy non-bool: the helper must coerce to True."""

    code = "oneadapter"

    def cancel_shipment(self, awb):
        return 1


class RowlessAdapter:
    """Serviceable + cheap, but no ShippingProvider row names its code."""

    code = "rowless"

    def check_serviceability(self, pincode, weight_grams, cod=False):
        from shipping.provider import ServiceabilityResult

        return ServiceabilityResult(serviceable=True, cod_available=True, eta_days=1)

    def quote(self, pincode, weight_grams, cod=False):
        from shipping.provider import QuoteResult

        return QuoteResult(price=Decimal("1.00"), currency="INR", eta_days=1)


class PricingBranchTests(CacheCleanTestCase):
    def test_garbage_adapter_price_falls_back_not_500(self):
        from shipping.pricing import adapter_shipping_amount

        ShippingProvider.objects.create(
            code="garbage", name="Garbage", tracking_url_template=""
        )
        with override_settings(
            SHIPPING_PROVIDER_ADAPTERS=["shipping.tests_shiprocket.GarbagePriceAdapter"]
        ):
            with self.assertLogs("shipping.pricing", level="ERROR"):
                self.assertIsNone(
                    adapter_shipping_amount(postal_code="411001", weight_grams=500)
                )

    def test_cod_wanted_but_unavailable_falls_back(self):
        from shipping.pricing import adapter_shipping_amount

        no_cod = (
            200,
            {
                "data": {
                    "available_courier_companies": [
                        {"freight_charge": 10, "cod": 0, "estimated_delivery_days": 2}
                    ]
                }
            },
        )
        transport = FakeTransport([LOGIN_OK, no_cod])
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            self.assertIsNone(
                adapter_shipping_amount(
                    postal_code="411001", weight_grams=500, cod=True
                )
            )

    def test_unexpected_adapter_error_falls_back(self):
        from shipping.pricing import adapter_shipping_amount

        sr_provider()

        class ExplodingTransport(FakeTransport):
            def request(self, method, url, headers=None, payload=None, timeout=None):
                raise RuntimeError("boom")

        with override_settings(
            **SR_SETTINGS, SHIPROCKET_TRANSPORT=ExplodingTransport([])
        ):
            with self.assertLogs("shipping.pricing", level="ERROR"):
                self.assertIsNone(
                    adapter_shipping_amount(postal_code="411001", weight_grams=500)
                )

    def test_adapter_without_provider_row_never_prices(self):
        # Parity with the booking hook: no active provider row -> the
        # adapter cannot book, so its quote must not charge the customer.
        from shipping.pricing import adapter_shipping_amount

        transport = FakeTransport([])
        with override_settings(
            SHIPPING_PROVIDER_ADAPTERS=["shipping.tests_shiprocket.RowlessAdapter"]
        ):
            with self.assertLogs("shipping.pricing", level="INFO"):
                self.assertIsNone(
                    adapter_shipping_amount(postal_code="411001", weight_grams=500)
                )
        self.assertEqual(transport.calls, [])

    def test_no_adapters_is_none(self):
        from shipping.pricing import adapter_shipping_amount

        with override_settings(SHIPPING_PROVIDER_ADAPTERS=[]):
            self.assertIsNone(
                adapter_shipping_amount(postal_code="411001", weight_grams=500)
            )


class ScanGateTests(CacheCleanTestCase):
    def test_delivered_shipment_ignores_further_scans(self):
        from shipping.lifecycle import append_carrier_scan
        from shipping.provider import CarrierScan

        provider = sr_provider()
        order = make_order()
        add_item(order)
        shipment = Shipment.objects.create(
            order=order, tracking_number="SR-DLV", provider=provider, status="delivered"
        )
        result = append_carrier_scan(shipment, CarrierScan(status="exception"))
        self.assertIsNone(result)
        self.assertEqual(ShipmentEvent.objects.filter(shipment=shipment).count(), 0)

    def test_out_of_order_scan_writes_nothing(self):
        from shipping.lifecycle import append_carrier_scan
        from shipping.provider import CarrierScan

        provider = sr_provider()
        order = make_order()
        add_item(order)
        shipment = Shipment.objects.create(
            order=order,
            tracking_number="SR-OOO",
            provider=provider,
            status="in_transit",
        )
        result = append_carrier_scan(shipment, CarrierScan(status="picked_up"))
        self.assertIsNone(result)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "in_transit")

    def test_cancel_with_provider_row_but_no_adapter_enabled(self):
        provider = sr_provider()
        order = make_order()
        add_item(order)
        shipment = Shipment.objects.create(
            order=order, tracking_number="SR-NOADAPT", provider=provider
        )
        with override_settings(SHIPPING_PROVIDER_ADAPTERS=[]):
            with self.assertLogs("shipping.lifecycle", level="WARNING"):
                self.assertFalse(cancel_shipment_booking(shipment))


class AdminCancelSeamTests(CacheCleanTestCase):
    def test_save_model_cancel_tells_the_carrier(self):
        from unittest import mock

        from orders.admin import OrderAdmin
        from orders.models import Order

        provider = sr_provider()
        order = make_order(status="pending", payment_status="pending")
        add_item(order)
        Shipment.objects.create(
            order=order, tracking_number="SR-ADMIN", provider=provider
        )
        admin_user = User.objects.create_superuser(
            username="sr-admin", email="a@example.com", password="pw12345!"
        )
        request = mock.Mock(user=admin_user)
        obj = Order.objects.get(pk=order.pk)
        obj.status = "cancelled"
        transport = FakeTransport([LOGIN_OK, (200, {"status": "success"})])
        site = mock.Mock()
        model_admin = OrderAdmin(Order, site)
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            model_admin.save_model(request, obj, mock.Mock(), change=True)
        self.assertEqual(
            transport.last("/orders/cancel/shipment/awbs")["payload"],
            {"awb": ["SR-ADMIN"]},
        )


class SettingsAndChecksTests(CacheCleanTestCase):
    def test_settings_glue_appends_only_when_enabled(self):
        from config.settings import _shipping_adapters_with_shiprocket

        path = "shipping.shiprocket.ShiprocketAdapter"
        self.assertEqual(_shipping_adapters_with_shiprocket([], False), [])
        self.assertEqual(_shipping_adapters_with_shiprocket([], True), [path])
        self.assertEqual(_shipping_adapters_with_shiprocket([path], True), [path])
        self.assertEqual(
            _shipping_adapters_with_shiprocket(["x.Y"], True), ["x.Y", path]
        )

    def test_enabled_without_credentials_is_boot_error_e003(self):
        with override_settings(
            SHIPPING_PROVIDER_ADAPTERS=["shipping.shiprocket.ShiprocketAdapter"],
            SHIPROCKET_EMAIL="",
            SHIPROCKET_PASSWORD="",
        ):
            errors = _shipping_adapter_check(None)
        self.assertEqual([e.id for e in errors], ["shipping.E003"])

    def test_enabled_with_credentials_is_clean(self):
        with override_settings(
            SHIPPING_PROVIDER_ADAPTERS=["shipping.shiprocket.ShiprocketAdapter"],
            SHIPROCKET_EMAIL="api@example.com",
            SHIPROCKET_PASSWORD="secret",
        ):
            self.assertEqual(_shipping_adapter_check(None), [])


class ConfirmationHookShiprocketTests(CacheCleanTestCase):
    def test_sale_committed_queues_intent_then_task_books(self):
        from unittest import mock

        from orders.lifecycle import LifecycleEvent
        from shipping.tasks import book_shipment_task

        sr_provider()
        order = make_order()
        add_item(order)
        transport = FakeTransport(
            [
                LOGIN_OK,
                (200, {"order_id": 9920, "shipment_id": 5520, "awb_code": "SR-HOOK"}),
                (200, {"label_url": "https://labels.example/SR-HOOK.pdf"}),
                PICKUP_OK,
            ]
        )
        event = LifecycleEvent(
            event="order.sale_committed",
            order_pk=order.pk,
            gateway_payment_id=None,
            amount_minor=None,
            source="test",
        )
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            with mock.patch.object(book_shipment_task, "delay") as delay:
                book_shipment_on_sale_committed(event)
            # Owner ruling: zero carrier calls in the confirmation path.
            self.assertEqual(transport.calls, [])
            shipment = Shipment.objects.get(order=order)
            self.assertEqual(shipment.tracking_number, f"shiprocket-{order.pk}")
            self.assertEqual(shipment.provider_order_id, f"shiprocket-{order.pk}")
            self.assertEqual(shipment.internal_note, "booking queued")
            self.assertEqual(shipment.cod_amount, Decimal("1048.99"))
            self.assertEqual(shipment.status, "label_created")
            delay.assert_called_once_with(shipment.pk)
            book_shipment_task.run(shipment.pk)
        shipment.refresh_from_db()
        self.assertEqual(shipment.tracking_number, "SR-HOOK")
        self.assertEqual(shipment.status, "label_created")
        self.assertEqual(shipment.internal_note, "")


class _RetryRequested(Exception):
    """Stand-in for celery's Retry signal when self.retry is mocked."""


class EnqueuedBookingTaskTests(CacheCleanTestCase):
    def _intent(self, transport_script=(), adapters=None, **order_overrides):
        from unittest import mock

        from orders.lifecycle import LifecycleEvent
        from shipping.tasks import book_shipment_task

        sr_provider()
        order = make_order(**order_overrides)
        add_item(order)
        transport = FakeTransport(list(transport_script))
        settings_kwargs = dict(SR_SETTINGS)
        if adapters is not None:
            settings_kwargs["SHIPPING_PROVIDER_ADAPTERS"] = adapters
        event = LifecycleEvent(
            event="order.sale_committed",
            order_pk=order.pk,
            gateway_payment_id=None,
            amount_minor=None,
            source="test",
        )
        with override_settings(**settings_kwargs, SHIPROCKET_TRANSPORT=transport):
            with mock.patch.object(book_shipment_task, "delay"):
                book_shipment_on_sale_committed(event)
        shipment = Shipment.objects.get(order=order)
        return shipment, transport

    def _settings(self, transport, adapters=None):
        kwargs = dict(SR_SETTINGS)
        if adapters is not None:
            kwargs["SHIPPING_PROVIDER_ADAPTERS"] = adapters
        return override_settings(**kwargs, SHIPROCKET_TRANSPORT=transport)

    def test_transient_failures_retry_with_same_order_id_then_book(self):
        from unittest import mock

        from shipping.tasks import book_shipment_task

        shipment, transport = self._intent(
            [
                LOGIN_OK,
                (503, {"message": "down"}),
                (503, {"message": "down"}),
                (200, {"order_id": 9930, "shipment_id": 5530, "awb_code": "SR-RETRY"}),
                (200, {"label_url": "https://labels.example/SR-RETRY.pdf"}),
                (500, {"message": "pickup down"}),
            ]
        )
        with self._settings(transport):
            for _attempt in (1, 2):
                with mock.patch.object(
                    book_shipment_task, "retry", side_effect=_RetryRequested
                ) as retry_mock:
                    with self.assertRaises(_RetryRequested):
                        book_shipment_task.run(shipment.pk)
                self.assertEqual(retry_mock.call_args.kwargs["countdown"], 30)
            # Third attempt books; pickup failure is tolerated (logged).
            with self.assertLogs("shipping.shiprocket", level="WARNING"):
                book_shipment_task.run(shipment.pk)
        shipment.refresh_from_db()
        self.assertEqual(shipment.tracking_number, "SR-RETRY")
        creates = [c for c in transport.calls if "/orders/create/adhoc" in c["url"]]
        self.assertEqual(len(creates), 3)
        bids = {c["payload"]["order_id"] for c in creates}
        self.assertEqual(bids, {f"shiprocket-{shipment.order_id}"})
        self.assertEqual(Shipment.objects.filter(order_id=shipment.order_id).count(), 1)

    def test_exhausted_retries_dead_letter_and_order_untouched(self):
        from shipping.tasks import book_shipment_task

        shipment, transport = self._intent([LOGIN_OK, (503, {"message": "down"})])
        with self._settings(transport):
            # Final attempt (retries already at the cap): Celery's retry()
            # would re-raise the adapter error, so exhaustion is decided
            # on the count -- the dead-letter must still land.
            book_shipment_task.push_request(retries=5)
            try:
                with self.assertLogs("shipping.tasks", level="ERROR"):
                    result = book_shipment_task.run(shipment.pk)
            finally:
                book_shipment_task.pop_request()
        self.assertEqual(result, shipment.pk)
        shipment.refresh_from_db()
        self.assertEqual(shipment.tracking_number, f"shiprocket-{shipment.order_id}")
        self.assertIn("booking failed", shipment.internal_note)
        self.assertIn("ShippingProviderUnavailable", shipment.internal_note)
        self.order = shipment.order
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "confirmed")

    def test_rerun_after_success_makes_no_second_create(self):
        from shipping.tasks import book_shipment_task

        shipment, transport = self._intent(
            [
                LOGIN_OK,
                (200, {"order_id": 9931, "shipment_id": 5531, "awb_code": "SR-ONCE"}),
                (200, {"label_url": "https://labels.example/SR-ONCE.pdf"}),
                PICKUP_OK,
            ]
        )
        with self._settings(transport):
            # JSON-encodable result (Devin delta): the pk, never the model.
            self.assertEqual(book_shipment_task.run(shipment.pk), shipment.pk)
            calls_after_first = len(transport.calls)
            self.assertEqual(book_shipment_task.run(shipment.pk), shipment.pk)
        self.assertEqual(len(transport.calls), calls_after_first)
        self.assertEqual(transport.count("/orders/create/adhoc"), 1)

    def test_fallback_first_adapter_fails_second_books_exactly_once(self):
        from shipping.tasks import book_shipment_task

        ShippingProvider.objects.create(
            code="fake", name="Fake", tracking_url_template=""
        )
        shipment, transport = self._intent(
            [LOGIN_OK, (503, {"message": "down"})],
            adapters=[
                "shipping.shiprocket.ShiprocketAdapter",
                "shipping.fake.FakeShippingAdapter",
            ],
        )
        with self._settings(
            transport,
            adapters=[
                "shipping.shiprocket.ShiprocketAdapter",
                "shipping.fake.FakeShippingAdapter",
            ],
        ):
            with self.assertLogs("shipping.tasks", level="WARNING"):
                book_shipment_task.run(shipment.pk)
        shipment.refresh_from_db()
        self.assertEqual(shipment.provider.code, "fake")
        self.assertEqual(shipment.tracking_number, f"FAKE{shipment.order_id:08d}")
        self.assertEqual(Shipment.objects.filter(order_id=shipment.order_id).count(), 1)

    def test_refunded_order_task_stands_down_without_carrier_call(self):
        from shipping.tasks import book_shipment_task

        shipment, transport = self._intent(payment_status="refunded")
        with self._settings(transport):
            with self.assertLogs("shipping.tasks", level="WARNING"):
                result = book_shipment_task.run(shipment.pk)
        self.assertEqual(result, shipment.pk)
        self.assertEqual(transport.calls, [])

    def test_cancelled_order_task_stands_down_without_carrier_call(self):
        from shipping.tasks import book_shipment_task

        shipment, transport = self._intent(status="pending", payment_status="pending")
        # The admin cancel writer's legal edge (pending -> cancelled).
        shipment.order.status = "cancelled"
        shipment.order.save(update_fields=["status"])
        with self._settings(transport):
            with self.assertLogs("shipping.tasks", level="WARNING"):
                book_shipment_task.run(shipment.pk)
        self.assertEqual(transport.calls, [])
        shipment.refresh_from_db()
        self.assertEqual(shipment.tracking_number, f"shiprocket-{shipment.order_id}")

    def test_enqueue_failure_leaves_intent_for_staff(self):
        from unittest import mock

        from orders.lifecycle import LifecycleEvent
        from shipping.tasks import book_shipment_task

        sr_provider()
        order = make_order(order_number="ORD-2026-009960")
        add_item(order)
        event = LifecycleEvent(
            event="order.sale_committed",
            order_pk=order.pk,
            gateway_payment_id=None,
            amount_minor=None,
            source="test",
        )
        with (
            override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=FakeTransport([])),
            mock.patch.object(
                book_shipment_task, "delay", side_effect=RuntimeError("broker down")
            ),
            self.assertLogs("shipping.lifecycle", level="ERROR"),
        ):
            book_shipment_on_sale_committed(event)
        shipment = Shipment.objects.get(order=order)
        self.assertEqual(shipment.internal_note, "booking queued")

    # task: PR215-delta1 -- duplicate emits enqueue/create only once.
    def test_duplicate_emit_before_booking_enqueues_once(self):
        from unittest import mock

        from orders.lifecycle import LifecycleEvent
        from shipping.tasks import book_shipment_task

        sr_provider()
        order = make_order(order_number="ORD-2026-009961")
        add_item(order)
        event = LifecycleEvent(
            event="order.sale_committed",
            order_pk=order.pk,
            gateway_payment_id=None,
            amount_minor=None,
            source="test",
        )
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=FakeTransport([])):
            with mock.patch.object(book_shipment_task, "delay") as delay:
                book_shipment_on_sale_committed(event)
                book_shipment_on_sale_committed(event)
        self.assertEqual(Shipment.objects.filter(order=order).count(), 1)
        delay.assert_called_once()

    def test_duplicate_emit_after_success_no_second_intent_or_create(self):
        from unittest import mock

        from orders.lifecycle import LifecycleEvent
        from shipping.tasks import book_shipment_task

        shipment, transport = self._intent(
            [
                LOGIN_OK,
                (200, {"order_id": 9932, "shipment_id": 5532, "awb_code": "SR-DUP"}),
                (200, {"label_url": "https://labels.example/SR-DUP.pdf"}),
                PICKUP_OK,
            ]
        )
        event = LifecycleEvent(
            event="order.sale_committed",
            order_pk=shipment.order_id,
            gateway_payment_id=None,
            amount_minor=None,
            source="test",
        )
        with self._settings(transport):
            book_shipment_task.run(shipment.pk)
            with mock.patch.object(book_shipment_task, "delay") as delay:
                book_shipment_on_sale_committed(event)
            delay.assert_not_called()
            book_shipment_task.run(shipment.pk)
        self.assertEqual(Shipment.objects.filter(order_id=shipment.order_id).count(), 1)
        self.assertEqual(transport.count("/orders/create/adhoc"), 1)

    # task: PR215-delta1 -- two pre-loaded instances of one intent: one create.
    def test_two_preloaded_instances_one_create(self):
        from shipping.lifecycle import BookingClaimLost, book_intent_shipment
        from shipping.provider import get_shipping_adapters

        shipment, transport = self._intent(
            [
                LOGIN_OK,
                (200, {"order_id": 9933, "shipment_id": 5533, "awb_code": "SR-TWO"}),
                (200, {"label_url": "https://labels.example/SR-TWO.pdf"}),
                PICKUP_OK,
            ]
        )
        worker_a = Shipment.objects.get(pk=shipment.pk)
        worker_b = Shipment.objects.get(pk=shipment.pk)
        with self._settings(transport):
            adapter = get_shipping_adapters()[0]
            book_intent_shipment(worker_a, adapter)
            with self.assertRaises(BookingClaimLost):
                book_intent_shipment(worker_b, adapter)
        self.assertEqual(transport.count("/orders/create/adhoc"), 1)
        shipment.refresh_from_db()
        self.assertEqual(shipment.tracking_number, "SR-TWO")

    # task: PR215-delta1 -- ambiguous timeout: park, never switch/re-create.
    def test_ambiguous_timeout_parks_and_retry_never_recreates(self):

        import requests

        from shipping.tasks import book_shipment_task

        class TimeoutAfterLogin:
            def __init__(self):
                self.calls = []

            def request(self, method, url, headers=None, payload=None, timeout=None):
                self.calls.append(url)
                if "/auth/login" in url:
                    return LOGIN_OK
                raise requests.Timeout("timed out")

        sr_provider()
        ShippingProvider.objects.create(
            code="fake", name="Fake", tracking_url_template=""
        )
        order = make_order(order_number="ORD-2026-009962")
        add_item(order)
        transport = TimeoutAfterLogin()
        shipment, _unused = self._intent_at(order, transport)
        adapters = [
            "shipping.shiprocket.ShiprocketAdapter",
            "shipping.fake.FakeShippingAdapter",
        ]
        settings_kwargs = dict(SR_SETTINGS, SHIPPING_PROVIDER_ADAPTERS=adapters)
        with override_settings(**settings_kwargs, SHIPROCKET_TRANSPORT=transport):
            with self.assertLogs("shipping.tasks", level="ERROR"):
                book_shipment_task.run(shipment.pk)
            shipment.refresh_from_db()
            self.assertTrue(
                shipment.internal_note.startswith("booking needs_attention:shiprocket"),
                shipment.internal_note,
            )
            creates_after_first = sum(
                "/orders/create/adhoc" in url for url in transport.calls
            )
            # Retry stands down at the claim: no second create, no fake switch.
            book_shipment_task.run(shipment.pk)
        self.assertEqual(creates_after_first, 1)
        self.assertEqual(
            sum("/orders/create/adhoc" in url for url in transport.calls), 1
        )
        shipment.refresh_from_db()
        self.assertEqual(shipment.tracking_number, f"shiprocket-{order.pk}")
        self.assertEqual(shipment.provider.code, "shiprocket")

    # task: PR215-delta2 -- post-create assign failure parks; retry no re-create.
    def test_post_create_assign_failure_parks_and_retry_never_recreates(self):
        from shipping.tasks import book_shipment_task

        shipment, transport = self._intent(
            [
                LOGIN_OK,
                (200, {"order_id": 7003, "shipment_id": 7103}),
                (500, {"message": "assign failed"}),
                (200, {"order_id": 7003, "shipment_id": 7103, "awb_code": "SR-LATE"}),
                (200, {"label_url": "https://labels.example/SR-LATE.pdf"}),
                PICKUP_OK,
            ]
        )
        with self._settings(transport):
            with self.assertLogs("shipping.tasks", level="ERROR"):
                self.assertEqual(book_shipment_task.run(shipment.pk), shipment.pk)
            shipment.refresh_from_db()
            self.assertTrue(
                shipment.internal_note.startswith("booking needs_attention:shiprocket"),
                shipment.internal_note,
            )
            self.assertIn("7003", shipment.internal_note)
            self.assertIn("7103", shipment.internal_note)
            calls_after_first = len(transport.calls)
            # Retry stands down at the parked claim: zero new carrier calls.
            self.assertEqual(book_shipment_task.run(shipment.pk), shipment.pk)
        self.assertEqual(len(transport.calls), calls_after_first)
        self.assertEqual(transport.count("/orders/create/adhoc"), 1)

    # task: PR215-delta2 characterization -- a definitive CREATE refusal
    # (before any carrier order exists) still releases and falls through.
    def test_definitive_create_refusal_still_releases_to_next_adapter(self):
        from shipping.tasks import book_shipment_task

        ShippingProvider.objects.create(
            code="fake", name="Fake", tracking_url_template=""
        )
        shipment, transport = self._intent(
            [LOGIN_OK, (422, {"message": "bad pin"})],
            adapters=[
                "shipping.shiprocket.ShiprocketAdapter",
                "shipping.fake.FakeShippingAdapter",
            ],
        )
        with self._settings(
            transport,
            adapters=[
                "shipping.shiprocket.ShiprocketAdapter",
                "shipping.fake.FakeShippingAdapter",
            ],
        ):
            with self.assertLogs("shipping.tasks", level="WARNING"):
                book_shipment_task.run(shipment.pk)
        shipment.refresh_from_db()
        self.assertEqual(shipment.provider.code, "fake")
        self.assertEqual(transport.count("/orders/create/adhoc"), 1)

    # task: PR215-delta2 -- login timeout: no order can exist, so retry.
    def test_login_timeout_releases_claim_and_retries(self):
        from unittest import mock

        import requests

        from shipping.tasks import book_shipment_task

        class LoginTimeout:
            def __init__(self):
                self.calls = []

            def request(self, method, url, headers=None, payload=None, timeout=None):
                self.calls.append(url)
                raise requests.Timeout("login timed out")

        sr_provider()
        order = make_order(order_number="ORD-2026-009963")
        add_item(order)
        transport = LoginTimeout()
        shipment, _unused = self._intent_at(order, transport)
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            with mock.patch.object(
                book_shipment_task, "retry", side_effect=_RetryRequested
            ) as retry_mock:
                with self.assertRaises(_RetryRequested):
                    book_shipment_task.run(shipment.pk)
            self.assertEqual(retry_mock.call_args.kwargs["countdown"], 30)
            shipment.refresh_from_db()
            self.assertEqual(shipment.internal_note, "booking queued")
            # Not parked: a second run retries the login again, no create.
            with mock.patch.object(
                book_shipment_task, "retry", side_effect=_RetryRequested
            ):
                with self.assertRaises(_RetryRequested):
                    book_shipment_task.run(shipment.pk)
        self.assertEqual(sum("/orders/create/adhoc" in u for u in transport.calls), 0)
        self.assertEqual(sum("/auth/login" in u for u in transport.calls), 2)

    # task: PR215-delta2 -- staff text survives a successful booking.
    def test_staff_note_preserved_through_successful_booking(self):
        from shipping.tasks import book_shipment_task

        shipment, transport = self._intent(
            [
                LOGIN_OK,
                (200, {"order_id": 9934, "shipment_id": 5534, "awb_code": "SR-STAFF"}),
                (200, {"label_url": "https://labels.example/SR-STAFF.pdf"}),
                PICKUP_OK,
            ]
        )
        Shipment.objects.filter(pk=shipment.pk).update(
            internal_note="booking queued\nwarehouse: fragile, pack extra"
        )
        with self._settings(transport):
            book_shipment_task.run(shipment.pk)
        shipment.refresh_from_db()
        self.assertEqual(shipment.tracking_number, "SR-STAFF")
        self.assertIn("warehouse: fragile, pack extra", shipment.internal_note)
        self.assertNotIn("booking queued", shipment.internal_note)
        self.assertNotIn("booking in progress", shipment.internal_note)

    def _intent_at(self, order, transport):
        from unittest import mock

        from orders.lifecycle import LifecycleEvent
        from shipping.tasks import book_shipment_task

        event = LifecycleEvent(
            event="order.sale_committed",
            order_pk=order.pk,
            gateway_payment_id=None,
            amount_minor=None,
            source="test",
        )
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            with mock.patch.object(book_shipment_task, "delay"):
                book_shipment_on_sale_committed(event)
        return Shipment.objects.get(order=order), transport

    # task: PR215-delta1 (P3b) -- permanent refusal dead-letters at once.
    def test_permanent_refusal_dead_letters_without_retry(self):
        from unittest import mock

        from shipping.tasks import book_shipment_task

        shipment, transport = self._intent(
            [LOGIN_OK, (400, {"message": "bad request"})]
        )
        with self._settings(transport):
            with mock.patch.object(
                book_shipment_task, "retry", side_effect=_RetryRequested
            ) as retry_mock:
                with self.assertLogs("shipping.tasks"):
                    result = book_shipment_task.run(shipment.pk)
        retry_mock.assert_not_called()
        self.assertEqual(result, shipment.pk)
        shipment.refresh_from_db()
        self.assertIn("booking failed", shipment.internal_note)
        self.assertIn("ShippingProviderRefused", shipment.internal_note)

    # task: PR215-delta1 -- a claimed intent makes no carrier call in worker 2.
    def test_claimed_intent_task_makes_no_carrier_call(self):
        from shipping.lifecycle import claim_booking_intent
        from shipping.provider import get_shipping_adapters
        from shipping.tasks import book_shipment_task

        shipment, transport = self._intent([])
        with self._settings(transport):
            self.assertTrue(claim_booking_intent(shipment, get_shipping_adapters()[0]))
            with self.assertLogs("shipping.tasks", level="WARNING"):
                self.assertEqual(book_shipment_task.run(shipment.pk), shipment.pk)
        self.assertEqual(transport.calls, [])
        shipment.refresh_from_db()
        self.assertEqual(shipment.internal_note, "booking in progress:shiprocket")


class StuckIntentHealTests(CacheCleanTestCase):
    """task: PR215-delta1 (P3a) heal rides the tracking poll."""

    def _intent(self, note="booking queued", age_minutes=30):
        from datetime import timedelta

        from django.utils import timezone

        provider = sr_provider()
        order = make_order(order_number=f"ORD-2026-00997{abs(hash(note)) % 10}")
        add_item(order)
        ref = f"shiprocket-{order.pk}"
        shipment = Shipment.objects.create(
            order=order,
            tracking_number=ref,
            provider=provider,
            provider_order_id=ref,
            internal_note=note,
            status="label_created",
        )
        Shipment.objects.filter(pk=shipment.pk).update(
            updated_at=timezone.now() - timedelta(minutes=age_minutes)
        )
        return shipment

    def test_stuck_queued_intent_reenqueued_once_per_window(self):
        from unittest import mock

        from shipping.tasks import book_shipment_task

        shipment = self._intent()
        transport = FakeTransport([])
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            with mock.patch.object(book_shipment_task, "delay") as delay:
                poll_shipment_tracking()
                poll_shipment_tracking()
        delay.assert_called_once_with(shipment.pk)

    def test_stale_claim_parks_needs_attention_without_enqueue(self):
        from unittest import mock

        from shipping.tasks import book_shipment_task

        shipment = self._intent(note="booking in progress:shiprocket")
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=FakeTransport([])):
            with mock.patch.object(book_shipment_task, "delay") as delay:
                with self.assertLogs("shipping.tasks", level="ERROR"):
                    poll_shipment_tracking()
        delay.assert_not_called()
        shipment.refresh_from_db()
        self.assertTrue(
            shipment.internal_note.startswith("booking needs_attention:shiprocket"),
            shipment.internal_note,
        )

    def test_fresh_intent_not_healed(self):
        from unittest import mock

        from shipping.tasks import book_shipment_task

        self._intent(age_minutes=0)
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=FakeTransport([])):
            with mock.patch.object(book_shipment_task, "delay") as delay:
                poll_shipment_tracking()
        delay.assert_not_called()

    # task: PR215-delta2 -- claim bumps updated_at, so heal sees a fresh claim.
    def test_fresh_claim_on_old_row_not_parked_by_heal(self):
        from unittest import mock

        from shipping.lifecycle import claim_booking_intent, release_booking_claim
        from shipping.provider import get_shipping_adapters
        from shipping.tasks import book_shipment_task

        shipment = self._intent()
        with override_settings(**SR_SETTINGS):
            adapter = get_shipping_adapters()[0]
            self.assertTrue(claim_booking_intent(shipment, adapter))
            with mock.patch.object(book_shipment_task, "delay") as delay:
                poll_shipment_tracking()
            delay.assert_not_called()
            shipment.refresh_from_db()
            self.assertTrue(
                shipment.internal_note.startswith("booking in progress:shiprocket"),
                shipment.internal_note,
            )
            self.assertTrue(release_booking_claim(shipment, adapter))
            shipment.refresh_from_db()
            self.assertTrue(
                shipment.internal_note.startswith("booking queued"),
                shipment.internal_note,
            )

    # task: PR215-delta2 -- staff replacing the note must not block heal/claim.
    def test_staff_replaced_note_heal_and_claim_proceed(self):
        from unittest import mock

        from shipping.lifecycle import claim_booking_intent
        from shipping.provider import get_shipping_adapters
        from shipping.tasks import book_shipment_task

        shipment = self._intent()
        Shipment.objects.filter(pk=shipment.pk).update(
            internal_note="warehouse: fragile, pack extra"
        )
        with override_settings(**SR_SETTINGS):
            with mock.patch.object(book_shipment_task, "delay") as delay:
                poll_shipment_tracking()
            delay.assert_called_once_with(shipment.pk)
            shipment.refresh_from_db()
            self.assertTrue(claim_booking_intent(shipment, get_shipping_adapters()[0]))
            shipment.refresh_from_db()
            self.assertTrue(
                shipment.internal_note.startswith("booking in progress:shiprocket"),
                shipment.internal_note,
            )
            self.assertIn("warehouse: fragile, pack extra", shipment.internal_note)

    # task: PR215-delta2 -- staff appending to the marker line is preserved.
    def test_staff_appended_note_claim_and_release_preserve_text(self):
        from shipping.lifecycle import claim_booking_intent, release_booking_claim
        from shipping.provider import get_shipping_adapters

        shipment = self._intent(
            note="booking queued\nwarehouse: fragile, pack extra", age_minutes=0
        )
        with override_settings(**SR_SETTINGS):
            adapter = get_shipping_adapters()[0]
            self.assertTrue(claim_booking_intent(shipment, adapter))
            shipment.refresh_from_db()
            self.assertTrue(
                shipment.internal_note.startswith("booking in progress:shiprocket"),
                shipment.internal_note,
            )
            self.assertIn("warehouse: fragile, pack extra", shipment.internal_note)
            self.assertTrue(release_booking_claim(shipment, adapter))
            shipment.refresh_from_db()
            self.assertTrue(
                shipment.internal_note.startswith("booking queued"),
                shipment.internal_note,
            )
            self.assertIn("warehouse: fragile, pack extra", shipment.internal_note)

    # task: PR215-delta2 -- stale-claim park keeps staff text.
    def test_stale_claim_park_preserves_staff_text(self):
        from unittest import mock

        from shipping.tasks import book_shipment_task

        shipment = self._intent(
            note="booking in progress:shiprocket\nwarehouse: fragile, pack extra"
        )
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=FakeTransport([])):
            with mock.patch.object(book_shipment_task, "delay") as delay:
                with self.assertLogs("shipping.tasks", level="ERROR"):
                    poll_shipment_tracking()
        delay.assert_not_called()
        shipment.refresh_from_db()
        self.assertTrue(
            shipment.internal_note.startswith("booking needs_attention:shiprocket"),
            shipment.internal_note,
        )
        self.assertIn("warehouse: fragile, pack extra", shipment.internal_note)

    # task: PR215-delta3 -- stale markerless snapshot cannot re-claim a booked row.
    def test_stale_snapshot_cannot_reclaim_completed_row(self):
        from unittest import mock

        from shipping import lifecycle
        from shipping.lifecycle import claim_booking_intent, release_booking_claim
        from shipping.provider import get_shipping_adapters

        shipment = self._intent(note="booking queued", age_minutes=0)
        with override_settings(**SR_SETTINGS):
            adapter = get_shipping_adapters()[0]
            self.assertTrue(claim_booking_intent(shipment, adapter))
            self.assertTrue(release_booking_claim(shipment, adapter))
            # Staff replace the note; the stale worker reads this snapshot,
            # then a concurrent worker completes the booking (AWB lands,
            # marker consumed, staff text restored verbatim as the note).
            Shipment.objects.filter(pk=shipment.pk).update(
                internal_note="warehouse: fragile, pack extra"
            )
            real_fresh = lifecycle._fresh_booking_row

            def stale_read(pk):
                row = real_fresh(pk)
                Shipment.objects.filter(pk=pk).update(
                    tracking_number="SR-DONE",
                    provider_order_id="9935",
                    internal_note=row[0],
                )
                return row

            with mock.patch.object(
                lifecycle, "_fresh_booking_row", side_effect=stale_read
            ):
                self.assertFalse(claim_booking_intent(shipment, adapter))
            shipment.refresh_from_db()
            self.assertEqual(shipment.tracking_number, "SR-DONE")
            self.assertEqual(shipment.internal_note, "warehouse: fragile, pack extra")

    # task: PR215-delta3 -- a dead-lettered row stays unclaimable.
    def test_dead_lettered_row_claim_refused_despite_staff_edit(self):
        from shipping.lifecycle import claim_booking_intent
        from shipping.provider import get_shipping_adapters
        from shipping.tasks import book_shipment_task

        shipment = self._intent(
            note="booking queued\nbooking failed: ShippingProviderRefused: bad",
            age_minutes=0,
        )
        transport = FakeTransport([])
        with override_settings(**SR_SETTINGS, SHIPROCKET_TRANSPORT=transport):
            adapter = get_shipping_adapters()[0]
            self.assertFalse(claim_booking_intent(shipment, adapter))
            with self.assertLogs("shipping.tasks", level="WARNING"):
                self.assertEqual(book_shipment_task.run(shipment.pk), shipment.pk)
            self.assertEqual(transport.calls, [])
            shipment.refresh_from_db()
            self.assertIn("booking failed:", shipment.internal_note)
            self.assertNotIn("booking in progress", shipment.internal_note)
            # Staff append must not resurrect the dead-lettered row.
            Shipment.objects.filter(pk=shipment.pk).update(
                internal_note=shipment.internal_note + "\nplease recheck"
            )
            self.assertFalse(claim_booking_intent(shipment, adapter))
            shipment.refresh_from_db()
            self.assertNotIn("booking in progress", shipment.internal_note)


class BlockingQuoteAdapter:
    """Quote blocks mid-checkout so a probe can try the cart lock (PR215-delta1)."""

    code = "blocking"
    entered = None
    release = None
    calls = 0

    def check_serviceability(self, pincode, weight_grams, cod=False):
        from shipping.provider import ServiceabilityResult

        type(self).calls += 1
        type(self).entered.set()
        type(self).release.wait(timeout=30)
        return ServiceabilityResult(serviceable=True, cod_available=True, eta_days=2)

    def quote(self, pincode, weight_grams, cod=False):
        from shipping.provider import QuoteResult

        return QuoteResult(price=Decimal("65.00"), currency="INR", eta_days=2)


class CheckoutNoLockAcrossNetworkTests(TransactionTestCase):
    """task: PR215-delta1 -- carrier call must not hold the cart row lock."""

    def test_cart_lock_free_during_blocked_carrier_quote(self):
        import threading
        from types import SimpleNamespace

        from django.db import connection

        from cart.models import Cart, CartItem
        from orders.views.checkout import _place_order
        from products.models import Product

        if connection.vendor != "postgresql":
            self.skipTest("row-lock probe needs PostgreSQL")

        BlockingQuoteAdapter.entered = threading.Event()
        BlockingQuoteAdapter.release = threading.Event()
        BlockingQuoteAdapter.calls = 0
        ShippingProvider.objects.create(
            code="blocking", name="Blocking", tracking_url_template=""
        )
        method = ShippingMethod.objects.create(code="standard", name="Standard")
        ShippingRate.objects.create(
            method=method, amount=Decimal("99.00"), postal_code_prefix="41"
        )
        buyer = User.objects.create_user(username="lockprobe")
        product = Product.objects.create(
            name="Lock Probe Attar",
            description="desc",
            price=Decimal("500.00"),
            size=50,
            category="attar",
            stock=10,
        )
        cart = Cart.objects.create(user=buyer)
        CartItem.objects.create(cart=cart, product=product, quantity=1)
        payload = {
            "full_name": "Lock Probe",
            "phone": "9876500011",
            "address": "1 Rose Lane",
            "city": "Pune",
            "state": "Maharashtra",
            "pincode": "411001",
        }
        request = SimpleNamespace(user=buyer, data=payload, headers={}, session=None)
        outcome = {}

        def run_checkout():
            from django.db import connections

            try:
                outcome["response"] = _place_order(request, None)
            except Exception as exc:  # surfaced by the assertions below
                outcome["error"] = exc
            finally:
                connections.close_all()

        settings_kwargs = {
            "SHIPPING_PROVIDER_ADAPTERS": [
                "shipping.tests_shiprocket.BlockingQuoteAdapter"
            ]
        }
        with override_settings(**settings_kwargs):
            worker = threading.Thread(target=run_checkout)
            worker.start()
            try:
                self.assertTrue(
                    BlockingQuoteAdapter.entered.wait(timeout=10),
                    "carrier quote never started",
                )
                # While the carrier call is blocked, this tx takes the cart
                # lock at once iff the quote resolved pre-lock.
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '3s'")
                    cursor.execute(
                        "SELECT id FROM cart_cart WHERE id = %s FOR UPDATE",
                        [cart.pk],
                    )
                    locked_pk = cursor.fetchone()[0]
                self.assertEqual(locked_pk, cart.pk)
            finally:
                BlockingQuoteAdapter.release.set()
                worker.join(timeout=30)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("error", outcome, repr(outcome.get("error")))
        self.assertEqual(outcome["response"].status_code, 201)
        order = Order.objects.get(user=buyer)
        self.assertEqual(order.shipping_amount, Decimal("65.00"))
        self.assertEqual(order.total_amount, Decimal("565.00"))


class AdminCancelRefireTests(CacheCleanTestCase):
    """task: PR215-delta1 (P3d) -- re-saving a cancelled order must not re-fire."""

    def test_resave_of_cancelled_order_does_not_refire_carrier_cancel(self):
        from unittest import mock

        from django.contrib.admin import site as admin_site
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory

        from orders.admin import OrderAdmin

        provider = sr_provider()
        order = make_order(
            order_number="ORD-2026-009963",
            status="cancelled",
            payment_status="pending",
        )
        add_item(order)
        Shipment.objects.create(
            order=order, tracking_number="SR-CXL-RESAVE", provider=provider
        )
        staff = User.objects.create_superuser(username="boss-resave")
        order_admin = OrderAdmin(Order, admin_site)
        request = RequestFactory().post(f"/admin/orders/order/{order.id}/change/")
        request.user = staff
        request.session = {}
        request._messages = FallbackStorage(request)
        obj = Order.objects.get(pk=order.pk)
        form = order_admin.get_form(request, obj)(
            data={
                "user": obj.user_id,
                "full_name": obj.full_name,
                "phone": obj.phone,
                "address": obj.address,
                "city": obj.city,
                "state": obj.state,
                "pincode": obj.pincode,
                "status": "cancelled",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
            },
            instance=obj,
        )
        self.assertTrue(form.is_valid(), form.errors)
        with mock.patch.object(lifecycle, "cancel_shipment_booking") as cancel_mock:
            order_admin.save_model(request, form.instance, form, change=True)
        cancel_mock.assert_not_called()
