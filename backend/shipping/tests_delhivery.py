"""F4 Delhivery pins: scripted transport, literal oracles, zero network.

Fixture shapes are the documented CONFIRMED ones (portal docs, 2026-12-14):
create form manifest + packages[].waybill response, delivery_codes
serviceability, ShipmentData tracking Scans, nested Shipment webhook,
api/kinko charge estimate total_amount, packing_slip pdf_download_link.
ASSUMED keys (create/label envelopes, webhook header) mirror delhivery.py's
ENDPOINTS table so the UAT pass edits one place.
"""

import json
from datetime import UTC
from decimal import Decimal
from types import SimpleNamespace

import requests
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from orders.models import Order, OrderItem
from products.models import Product
from shipping import views as shipping_views
from shipping.booking_hook import book_shipment_on_sale_committed
from shipping.checks import _shipping_adapter_check
from shipping.delhivery import (
    DelhiveryAdapter,
    ShippingProviderRefused,
    ShippingProviderUnavailable,
    map_carrier_status,
    quote_cache_key,
    weight_slab_grams,
)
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
from shipping.tasks import poll_shipment_tracking

# Portal-docs serviceability sample keys (FAQ): postal_code{pre_paid,cod,remarks}.
SERVICEABLE = (
    200,
    {
        "delivery_codes": [
            {
                "postal_code": {
                    "pin": 411001,
                    "pre_paid": "Y",
                    "cod": "Y",
                    "pickup": "Y",
                    "remarks": "",
                }
            }
        ]
    },
)
EMBARGO = (
    200,
    {
        "delivery_codes": [
            {
                "postal_code": {
                    "pin": 411001,
                    "pre_paid": "Y",
                    "cod": "Y",
                    "remarks": "Embargo",
                }
            }
        ]
    },
)
NO_COD = (
    200,
    {
        "delivery_codes": [
            {
                "postal_code": {
                    "pin": 411001,
                    "pre_paid": "Y",
                    "cod": "N",
                    "remarks": "",
                }
            }
        ]
    },
)
UNSERVICEABLE = (200, {"delivery_codes": []})
# Invoice/charges docs: total_amount is the (approximate) charge.
QUOTE_OK = (200, {"total_amount": 74.10, "gross_amount": 62.8, "tax_amount": 11.3})
CREATE_OK = (
    200,
    {"success": True, "packages": [{"waybill": "DLH-AWB-1", "status": "Success"}]},
)
LABEL_OK = (
    200,
    {
        "packages": [{"pdf_download_link": "https://labels.example/DLH-AWB-1.pdf"}],
        "packages_found": 1,
    },
)
PICKUP_OK = (201, {"pickup_id": 77, "message": "Pickup scheduled"})

DLH_SETTINGS = {
    "SHIPPING_PROVIDER_ADAPTERS": ["shipping.delhivery.DelhiveryAdapter"],
    "DELHIVERY_TOKEN": "token-1",
    "DELHIVERY_CLIENT_NAME": "TestClient",
    "DELHIVERY_WEBHOOK_TOKEN": "whsec-dlh",
    "DELHIVERY_PICKUP_LOCATION": "Warehouse",
    "SHIPPING_PICKUP_ADDRESS": {"pincode": "400001"},
    "SHIPPING_PICKUP_NAME": "Warehouse",
}


class FakeTransport:
    """Scripted wire: pops one (status, body) per call, records every call."""

    def __init__(self, script=()):
        self.script = list(script)
        self.calls = []

    def request(self, method, url, headers=None, payload=None, timeout=None, form=None):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers or {}),
                "payload": payload,
                "form": form,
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
    kwargs.setdefault("token", "token-1")
    kwargs.setdefault("client_name", "TestClient")
    kwargs.setdefault("webhook_token", "whsec-dlh")
    kwargs.setdefault("pickup_location", "Warehouse")
    return DelhiveryAdapter(transport=transport, **kwargs)


def make_order(**overrides):
    from django.contrib.auth.models import User

    number = overrides.get("order_number", "ORD-2026-009951")
    buyer, _ = User.objects.get_or_create(
        username=f"dlh-{number.lower()}",
        defaults={"email": f"{number.lower()}@example.com"},
    )
    fields = {
        "user": buyer,
        "order_number": number,
        "full_name": "Delh Buyer",
        "phone": "9876500011",
        "address": "1 Rose Lane",
        "city": "Pune",
        "state": "Maharashtra",
        "pincode": "411001",
        "total_amount": Decimal("1048.99"),
        "status": "confirmed",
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


def dlh_provider():
    return ShippingProvider.objects.create(
        code="delhivery", name="Delhivery", tracking_url_template=""
    )


def _manifest(transport, needle="/api/cmu/create.json"):
    form = transport.last(needle)["form"]
    return json.loads(form["data"])


class CacheCleanTestCase(TestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()


class RequestsTransportTests(TestCase):
    def test_json_and_form_bodies_on_the_wire(self):
        from unittest import mock

        from shipping.delhivery import RequestsTransport

        response = mock.Mock(status_code=200)
        response.json.return_value = {"ok": True}
        with mock.patch.object(requests, "request", return_value=response) as req:
            status, body = RequestsTransport().request(
                "POST",
                "https://x.example/y",
                headers={"Authorization": "Token t"},
                form={"format": "json", "data": "{}"},
                timeout=3,
            )
        self.assertEqual((status, body), (200, {"ok": True}))
        # Method and URL reach the wire as positional args (mutant: either
        # dropped still "works" against a Mock, so pin them literally).
        self.assertEqual(req.call_args.args[0], "POST")
        self.assertEqual(req.call_args.args[1], "https://x.example/y")
        self.assertEqual(req.call_args.kwargs["timeout"], 3)
        self.assertEqual(req.call_args.kwargs["data"], {"format": "json", "data": "{}"})
        self.assertIsNone(req.call_args.kwargs["json"])

    def test_json_payload_branch_sends_json_and_no_data(self):
        from unittest import mock

        from shipping.delhivery import RequestsTransport

        response = mock.Mock(status_code=201)
        response.json.return_value = {"pickup_id": 1}
        with mock.patch.object(requests, "request", return_value=response) as req:
            status, body = RequestsTransport().request(
                "POST", "https://x.example/y", payload={"a": 1}, timeout=3
            )
        self.assertEqual((status, body), (201, {"pickup_id": 1}))
        self.assertEqual(req.call_args.kwargs["json"], {"a": 1})
        self.assertIsNone(req.call_args.kwargs["data"])
        # Default headers normalise to an empty dict, never a crash.
        self.assertEqual(req.call_args.kwargs["headers"], {})

    def test_non_json_body_falls_back_to_text(self):
        from unittest import mock

        from shipping.delhivery import RequestsTransport

        response = mock.Mock(status_code=502)
        response.json.side_effect = ValueError("no json")
        response.text = "bad gateway"
        with mock.patch.object(requests, "request", return_value=response):
            status, body = RequestsTransport().request("GET", "https://x.example/y")
        self.assertEqual((status, body), (502, "bad gateway"))

    def test_transport_error_raises_unavailable(self):
        from unittest import mock

        import requests

        from shipping.delhivery import RequestsTransport

        with mock.patch.object(
            requests,
            "request",
            side_effect=requests.ConnectionError("down"),
        ):
            with self.assertRaises(ShippingProviderUnavailable) as caught:
                RequestsTransport().request("GET", "https://x.example/y")
        self.assertIsInstance(caught.exception.__cause__, requests.ConnectionError)
        # No response arrived: the outcome is ambiguous (never released).
        self.assertTrue(caught.exception.ambiguous)
        # The message names the failure class (ops reads it in booking notes).
        self.assertIn("delhivery transport failed", str(caught.exception))
        self.assertIn("ConnectionError", str(caught.exception))


class DefaultTransportTests(TestCase):
    def test_default_transport_is_lazy_created_then_cached(self):
        from shipping.delhivery import RequestsTransport

        adapter = DelhiveryAdapter()
        # Unset -- not some falsy stand-in -- is the lazy sentinel.
        self.assertIsNone(adapter._default_transport)
        created = adapter._transport_now()
        self.assertIsInstance(created, RequestsTransport)
        self.assertIs(adapter._transport_now(), created)


class AuthTests(CacheCleanTestCase):
    def test_static_token_header_on_every_call_no_login(self):
        transport = FakeTransport([SERVICEABLE, QUOTE_OK])
        adapter = make_adapter(transport)
        adapter.check_serviceability("411001", 500)
        adapter.quote("411001", 500)
        self.assertEqual(len(transport.calls), 2)
        for call in transport.calls:
            self.assertEqual(call["headers"]["Authorization"], "Token token-1")
        self.assertEqual(transport.count("/api/cmu/create.json"), 0)

    def test_missing_token_raises_before_any_call(self):
        transport = FakeTransport([])
        adapter = make_adapter(transport, token="")
        with self.assertRaises(ShippingProviderUnavailable):
            adapter.quote("411001", 500)
        self.assertEqual(transport.calls, [])

    def test_http_base_url_override_is_refused_before_the_wire(self):
        transport = FakeTransport([])
        adapter = make_adapter(transport)
        with override_settings(DELHIVERY_BASE_URL="http://insecure.example"):
            with self.assertRaises(ShippingProviderUnavailable):
                adapter.quote("411001", 500)
        self.assertEqual(transport.calls, [])

    def test_broken_cache_never_breaks_quote(self):
        transport = FakeTransport([QUOTE_OK])
        adapter = make_adapter(transport, cache=BrokenCache())
        with self.assertLogs("shipping.delhivery", level="WARNING"):
            result = adapter.quote("411001", 500)
        self.assertEqual(result.price, Decimal("74.10"))


class ServiceabilityTests(CacheCleanTestCase):
    def test_serviceability_mapping_literals(self):
        transport = FakeTransport([SERVICEABLE])
        result = make_adapter(transport).check_serviceability("411001", 500)
        self.assertTrue(result.serviceable)
        self.assertTrue(result.cod_available)
        self.assertIsNone(result.eta_days)
        self.assertIn(
            "filter_codes=411001", transport.last("/c/api/pin-codes/json/")["url"]
        )

    def test_embargo_and_empty_are_unserviceable(self):
        transport = FakeTransport([EMBARGO, UNSERVICEABLE])
        adapter = make_adapter(transport)
        self.assertFalse(adapter.check_serviceability("411001", 500).serviceable)
        self.assertFalse(adapter.check_serviceability("999999", 500).serviceable)

    def test_cod_requested_against_no_cod_pin_is_unserviceable(self):
        transport = FakeTransport([NO_COD, NO_COD])
        adapter = make_adapter(transport)
        prepaid = adapter.check_serviceability("411001", 500)
        self.assertTrue(prepaid.serviceable)
        self.assertFalse(prepaid.cod_available)
        cod = adapter.check_serviceability("411001", 500, cod=True)
        self.assertFalse(cod.serviceable)
        self.assertFalse(cod.cod_available)

    def test_postal_code_as_list_unwraps_first_entry(self):
        body = (
            200,
            {
                "delivery_codes": [
                    {"postal_code": [{"pre_paid": "Y", "cod": "Y", "remarks": ""}]}
                ]
            },
        )
        transport = FakeTransport([body])
        result = make_adapter(transport).check_serviceability("411001", 500)
        self.assertTrue(result.serviceable)
        self.assertTrue(result.cod_available)

    def test_malformed_serviceability_body_raises_unavailable(self):
        transport = FakeTransport([(200, {"unexpected": True})])
        with self.assertRaises(ShippingProviderUnavailable):
            make_adapter(transport).check_serviceability("411001", 500)


class QuoteTests(CacheCleanTestCase):
    def test_quote_price_eta_and_wire_params(self):
        transport = FakeTransport([QUOTE_OK])
        with override_settings(SHIPPING_PICKUP_ADDRESS={"pincode": "400001"}):
            result = make_adapter(transport).quote("411001", 600, cod=True)
        self.assertEqual(result.price, Decimal("74.10"))
        self.assertEqual(result.currency, "INR")
        self.assertIsNone(result.eta_days)
        url = transport.last("/api/kinko/v1/invoice/charges/.json")["url"]
        self.assertIn("cgm=600", url)
        self.assertIn("o_pin=400001", url)
        self.assertIn("d_pin=411001", url)
        self.assertIn("pt=COD", url)
        self.assertIn("ss=Delivered", url)
        self.assertIn("md=S", url)

    def test_quote_list_envelope_and_prepaid_pt(self):
        transport = FakeTransport([(200, [{"total_amount": "55.00"}])])
        result = make_adapter(transport).quote("411001", 500)
        self.assertEqual(result.price, Decimal("55.00"))
        self.assertIn("pt=Pre-paid", transport.last("/invoice/charges/")["url"])

    def test_quote_without_price_raises_unavailable(self):
        transport = FakeTransport([(200, {"gross_amount": 10})])
        with self.assertRaises(ShippingProviderUnavailable):
            make_adapter(transport).quote("411001", 500)

    def test_quote_cache_slab_counts(self):
        transport = FakeTransport([QUOTE_OK, QUOTE_OK])
        adapter = make_adapter(transport)
        adapter.quote("411001", 600)
        adapter.quote("411001", 900)  # same 1000g slab: cache hit
        self.assertEqual(transport.count("/invoice/charges/"), 1)
        adapter.quote("411001", 1100)  # 1500g slab: refetch
        self.assertEqual(transport.count("/invoice/charges/"), 2)

    def test_weight_slab_literals(self):
        self.assertEqual(weight_slab_grams(0), 0)
        self.assertEqual(weight_slab_grams(1), 500)
        self.assertEqual(weight_slab_grams(501), 1000)

    def test_cache_key_shape(self):
        key = quote_cache_key("411001", 600, cod=True, origin="400001")
        self.assertTrue(key.startswith("delhivery:quote:"))
        self.assertEqual(
            key, quote_cache_key("411001", 1000, cod=True, origin="400001")
        )
        self.assertNotEqual(
            key, quote_cache_key("411002", 600, cod=True, origin="400001")
        )
        self.assertNotEqual(
            key, quote_cache_key("411001", 600, cod=True, origin="110001")
        )
        # Gate audit: COD and prepaid quotes are different money answers and
        # must never share a cache entry.
        self.assertNotEqual(
            key, quote_cache_key("411001", 600, cod=False, origin="400001")
        )

    def test_cod_quote_does_not_serve_prepaid_from_cache(self):
        transport = FakeTransport([QUOTE_OK, QUOTE_OK])
        adapter = make_adapter(transport)
        adapter.quote("411001", 600, cod=True)
        self.assertIn("pt=COD", transport.last("/invoice/charges/")["url"])
        adapter.quote("411001", 600, cod=False)
        self.assertEqual(transport.count("/invoice/charges/"), 2)
        self.assertIn("pt=Pre-paid", transport.last("/invoice/charges/")["url"])

    def test_origin_switch_refetches_quote(self):
        transport = FakeTransport([QUOTE_OK, QUOTE_OK])
        adapter = make_adapter(transport)
        with override_settings(SHIPPING_PICKUP_ADDRESS={"pincode": "400001"}):
            adapter.quote("411001", 600)
            adapter.quote("411001", 600)  # same origin: cache hit
        self.assertEqual(transport.count("/invoice/charges/"), 1)
        with override_settings(SHIPPING_PICKUP_ADDRESS={"pincode": "110001"}):
            adapter.quote("411001", 600)  # warehouse moved: fresh estimate
        self.assertEqual(transport.count("/invoice/charges/"), 2)
        self.assertIn("o_pin=110001", transport.last("/invoice/charges/")["url"])

    def test_non_inr_quote_raises_before_the_wire(self):
        transport = FakeTransport([])
        with override_settings(DEFAULT_CURRENCY="USD"):
            with self.assertRaises(ShippingProviderUnavailable):
                make_adapter(transport).quote("411001", 500)
        self.assertEqual(transport.calls, [])


class BookingTests(CacheCleanTestCase):
    def _cod_order(self):
        order = make_order()
        add_item(order)
        return order

    def test_book_payload_literals_and_record(self):
        order = self._cod_order()
        transport = FakeTransport([CREATE_OK, LABEL_OK, PICKUP_OK])
        record = make_adapter(transport).book_shipment(
            order=order, parcel=build_parcel(order)
        )
        self.assertEqual(record.awb, "DLH-AWB-1")
        self.assertEqual(record.provider_order_id, f"delhivery-{order.pk}")
        self.assertEqual(record.label_url, "https://labels.example/DLH-AWB-1.pdf")
        call = transport.last("/api/cmu/create.json")
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["form"]["format"], "json")
        self.assertIsNone(call["payload"])
        manifest = json.loads(call["form"]["data"])
        self.assertEqual(manifest["pickup_location"], {"name": "Warehouse"})
        shipment = manifest["shipments"][0]
        self.assertEqual(shipment["order"], f"delhivery-{order.pk}")
        self.assertEqual(shipment["payment_mode"], "COD")
        # F1 helper binding: collectable equals the order total exactly.
        self.assertEqual(shipment["cod_amount"], "1048.99")
        self.assertEqual(shipment["total_amount"], "1048.99")
        self.assertEqual(shipment["pin"], "411001")
        self.assertEqual(shipment["weight"], "500")
        self.assertEqual(shipment["client"], "TestClient")
        self.assertEqual(shipment["waybill"], "")
        label_url = transport.last("/api/p/packing_slip")["url"]
        self.assertIn("wbns=DLH-AWB-1", label_url)
        self.assertIn("pdf=True", label_url)
        pickup = transport.last("/fm/request/new/")
        self.assertEqual(pickup["payload"]["pickup_location"], "Warehouse")
        self.assertEqual(pickup["payload"]["expected_package_count"], 1)
        self.assertEqual(len(pickup["payload"]["pickup_date"]), 10)

    def test_prepaid_payload_has_no_cod_amount(self):
        order = make_order(payment_method="prepaid", payment_status="paid")
        add_item(order)
        transport = FakeTransport([CREATE_OK, LABEL_OK, PICKUP_OK])
        make_adapter(transport).book_shipment(order=order, parcel=build_parcel(order))
        shipment = _manifest(transport)["shipments"][0]
        self.assertEqual(shipment["payment_mode"], "Prepaid")
        self.assertNotIn("cod_amount", shipment)

    def test_label_failure_keeps_booking_without_label(self):
        order = self._cod_order()
        transport = FakeTransport([CREATE_OK, (500, {"error": "down"}), PICKUP_OK])
        with self.assertLogs("shipping.delhivery", level="WARNING"):
            record = make_adapter(transport).book_shipment(
                order=order, parcel=build_parcel(order)
            )
        self.assertEqual(record.awb, "DLH-AWB-1")
        self.assertIsNone(record.label_url)

    def test_pickup_failure_never_rolls_back_booking(self):
        order = self._cod_order()
        transport = FakeTransport([CREATE_OK, LABEL_OK, (500, {"error": "down"})])
        with self.assertLogs("shipping.delhivery", level="WARNING"):
            record = make_adapter(transport).book_shipment(
                order=order, parcel=build_parcel(order)
            )
        self.assertEqual(record.awb, "DLH-AWB-1")

    def test_pickup_slot_resolved_in_warehouse_timezone(self):
        from datetime import datetime
        from unittest import mock

        # 2026-01-02 06:30 UTC == 12:00 IST at the warehouse (14:30 in
        # Singapore): the 14:00 slot is still today at the warehouse even
        # though the app TIME_ZONE clock already passed it.
        fixed = datetime(2026, 1, 2, 6, 30, tzinfo=UTC)
        transport = FakeTransport([PICKUP_OK, PICKUP_OK])
        adapter = make_adapter(transport)
        with (
            override_settings(
                DELHIVERY_PICKUP_TIME="14:00:00", TIME_ZONE="Asia/Singapore"
            ),
            mock.patch.object(timezone, "now", return_value=fixed),
        ):
            adapter.generate_pickup()
            ahead = transport.last("/fm/request/new/")["payload"]
        self.assertEqual(ahead["pickup_date"], "2026-01-02")
        with (
            override_settings(
                DELHIVERY_PICKUP_TIME="11:00:00", TIME_ZONE="Asia/Singapore"
            ),
            mock.patch.object(timezone, "now", return_value=fixed),
        ):
            adapter.generate_pickup()
            elapsed = transport.last("/fm/request/new/")["payload"]
        self.assertEqual(elapsed["pickup_date"], "2026-01-03")
        self.assertEqual(elapsed["pickup_time"], "11:00:00")

    def test_pickup_invalid_time_falls_back_to_default_slot(self):
        transport = FakeTransport([PICKUP_OK])
        adapter = make_adapter(transport)
        with override_settings(DELHIVERY_PICKUP_TIME="not-a-time"):
            adapter.generate_pickup()
        self.assertEqual(
            transport.last("/fm/request/new/")["payload"]["pickup_time"],
            "14:00:00",
        )

    def test_pickup_standalone_201_is_success(self):
        transport = FakeTransport([PICKUP_OK])
        self.assertTrue(make_adapter(transport).generate_pickup())
        self.assertEqual(
            transport.last("/fm/request/new/")["payload"]["pickup_location"],
            "Warehouse",
        )

    def test_create_refusal_and_outage_map_to_core_exceptions(self):
        order = self._cod_order()
        refused = FakeTransport([(422, {"error": "bad pin"})])
        with self.assertRaises(ShippingProviderRefused):
            make_adapter(refused).book_shipment(order=order, parcel=build_parcel(order))
        # Gate audit: HTTP 400 is a definitive refusal on create too.
        bad_request = FakeTransport([(400, {"error": "invalid address"})])
        with self.assertRaises(ShippingProviderRefused):
            make_adapter(bad_request).book_shipment(
                order=order, parcel=build_parcel(order)
            )
        down = FakeTransport([(503, {"error": "down"})])
        with self.assertRaises(ShippingProviderUnavailable) as caught:
            make_adapter(down).book_shipment(order=order, parcel=build_parcel(order))
        # A gateway 5xx on create may mask a committed manifest: ambiguous,
        # so the booking claim parks instead of releasing a duplicate retry.
        self.assertTrue(caught.exception.ambiguous)
        gateway = FakeTransport([(504, {"error": "gateway timeout"})])
        with self.assertRaises(ShippingProviderUnavailable) as caught:
            make_adapter(gateway).book_shipment(order=order, parcel=build_parcel(order))
        self.assertTrue(caught.exception.ambiguous)

    def test_create_success_false_is_refused_no_waybill_is_ambiguous(self):
        order = self._cod_order()
        refused = FakeTransport([(200, {"success": False, "rmk": "bad address"})])
        with self.assertRaises(ShippingProviderRefused):
            make_adapter(refused).book_shipment(order=order, parcel=build_parcel(order))
        ambiguous = FakeTransport([(200, {"success": True, "packages": []})])
        with self.assertRaises(ShippingProviderUnavailable) as caught:
            make_adapter(ambiguous).book_shipment(
                order=order, parcel=build_parcel(order)
            )
        self.assertTrue(caught.exception.ambiguous)

    def test_missing_client_name_raises_before_the_wire(self):
        order = self._cod_order()
        transport = FakeTransport([])
        with self.assertRaises(ShippingProviderUnavailable):
            make_adapter(transport, client_name="").book_shipment(
                order=order, parcel=build_parcel(order)
            )
        self.assertEqual(transport.calls, [])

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
        dlh_provider()
        order = self._cod_order()
        transport = FakeTransport([CREATE_OK, LABEL_OK, PICKUP_OK])
        shipment = book_shipment(order, make_adapter(transport))
        self.assertEqual(shipment.tracking_number, "DLH-AWB-1")
        self.assertEqual(shipment.provider_order_id, f"delhivery-{order.pk}")
        self.assertEqual(shipment.label_url, "https://labels.example/DLH-AWB-1.pdf")
        self.assertEqual(shipment.cod_amount, Decimal("1048.99"))


class CancelTests(CacheCleanTestCase):
    def test_cancel_payload_literal_by_waybill(self):
        transport = FakeTransport([(200, {"success": True})])
        self.assertTrue(make_adapter(transport).cancel_shipment("DLH-AWB-1"))
        call = transport.last("/api/p/edit")
        self.assertEqual(
            call["payload"], {"waybill": "DLH-AWB-1", "cancellation": "true"}
        )

    def test_cancel_booking_through_enabled_adapter(self):
        provider = dlh_provider()
        order = make_order()
        add_item(order)
        shipment = Shipment.objects.create(
            order=order, tracking_number="DLH-CXL", provider=provider
        )
        transport = FakeTransport([(200, {"success": True})])
        with override_settings(**DLH_SETTINGS, DELHIVERY_TRANSPORT=transport):
            self.assertTrue(cancel_shipment_booking(shipment))


def _tracking_body(scans, status=None):
    shipment = {
        "AWB": "DLH-AWB-1",
        "Status": status
        or {
            "Status": "Delivered",
            "StatusDateTime": "2026-01-06T10:00:00.000",
            "StatusLocation": "Pune Hub",
        },
    }
    if scans is not None:
        shipment["Scans"] = scans
    return (200, {"ShipmentData": [{"Shipment": shipment}]})


def _scan(label, day):
    return {
        "ScanDetail": {
            "Scan": label,
            "ScanDateTime": f"2026-01-0{day}T10:00:00.000",
            "ScannedLocation": "Hub",
        }
    }


class TrackingMappingTests(CacheCleanTestCase):
    def test_every_core_status_maps_and_order_is_chronological(self):
        scans = [
            _scan("NDR", 6),
            _scan("RTO Delivered", 5),
            _scan("Delivered", 4),
            _scan("Out for Delivery", 3),
            _scan("In Transit", 2),
            _scan("Picked Up", 1),
        ]
        transport = FakeTransport([_tracking_body(scans)])
        result = make_adapter(transport).fetch_tracking("DLH-AWB-1")
        self.assertEqual(
            [scan.status for scan in result],
            [
                "picked_up",
                "in_transit",
                "out_for_delivery",
                "delivered",
                "rto",
                "exception",
            ],
        )
        self.assertEqual(result[0].occurred_at.day, 1)
        self.assertIn(
            "waybill=DLH-AWB-1", transport.last("/api/v1/packages/json/")["url"]
        )

    def test_status_only_body_synthesizes_one_scan(self):
        transport = FakeTransport([_tracking_body(None)])
        result = make_adapter(transport).fetch_tracking("DLH-AWB-1")
        self.assertEqual([scan.status for scan in result], ["delivered"])
        self.assertEqual(result[0].location, "Pune Hub")

    def test_pre_pickup_scans_are_skipped_not_applied(self):
        manifested = {
            "Status": "Manifested",
            "StatusDateTime": "2026-01-01T10:00:00.000",
            "StatusLocation": "Hub",
        }
        transport = FakeTransport(
            [
                _tracking_body(
                    [_scan("Manifested", 1), _scan("Pickup Scheduled", 2)],
                    status=manifested,
                )
            ]
        )
        self.assertEqual(make_adapter(transport).fetch_tracking("DLH-AWB-1"), [])

    def test_non_dict_scan_skipped(self):
        transport = FakeTransport([_tracking_body(["junk", _scan("In Transit", 2)])])
        result = make_adapter(transport).fetch_tracking("DLH-AWB-1")
        self.assertEqual([scan.status for scan in result], ["in_transit"])

    def test_rto_progress_is_non_settling_and_unknown_raises(self):
        # Only a completed return settles COD; in-flight returns are
        # non-settling in_transit (never exception: a QC hold there would
        # suppress the completion's restock) and unknown RTO* words raise.
        for label in ("RTO INITIATED", "RTO IN TRANSIT", "RTO", "Return to Origin"):
            self.assertEqual(map_carrier_status(label), "in_transit")
        self.assertEqual(map_carrier_status("RTO Delivered"), "rto")
        with self.assertRaises(UnknownCarrierStatus):
            map_carrier_status("RTO - WH")
        self.assertEqual(map_carrier_status(" out for delivery "), "out_for_delivery")

    def test_rto_progress_then_completion_in_one_history(self):
        # Devin round 2: an in-flight return entry must not abort the parse
        # (even a later RTO Delivered would be discarded) nor QC-hold it.
        scans = [_scan("Picked Up", 1), _scan("Return to Origin", 2)]
        transport = FakeTransport([_tracking_body(scans)])
        result = make_adapter(transport).fetch_tracking("DLH-AWB-1")
        self.assertEqual([scan.status for scan in result], ["picked_up", "in_transit"])
        transport = FakeTransport(
            [_tracking_body([_scan("Return to Origin", 2), _scan("RTO Delivered", 3)])]
        )
        result = make_adapter(transport).fetch_tracking("DLH-AWB-1")
        self.assertEqual([scan.status for scan in result], ["in_transit", "rto"])

    def test_rto_completion_after_progress_still_restocks_cod(self):
        from shipping.lifecycle import append_carrier_scan

        order = make_order()
        add_item(order)
        provider = dlh_provider()
        shipment = Shipment.objects.create(
            order=order,
            tracking_number="DLH-AWB-RTO",
            provider=provider,
            status="dispatched",
            cod_amount=Decimal("1048.99"),
        )
        transport = FakeTransport(
            [_tracking_body([_scan("RTO Initiated", 2), _scan("RTO Delivered", 3)])]
        )
        with override_settings(**DLH_SETTINGS, DELHIVERY_TRANSPORT=transport):
            for scan in make_adapter(transport).fetch_tracking("DLH-AWB-RTO"):
                append_carrier_scan(shipment, scan)
        shipment.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(shipment.status, "exception")
        self.assertEqual(order.payment_status, "cod_refused")
        # No QC hold was flagged by the in-flight return, so the final scan
        # took the ordinary refused path (note carries no QC marker).
        self.assertNotIn("QC hold", shipment.internal_note or "")
        with self.assertRaises(UnknownCarrierStatus):
            map_carrier_status("TELEPORTED")
        transport = FakeTransport([_tracking_body([_scan("TELEPORTED", 1)])])
        with self.assertRaises(UnknownCarrierStatus):
            make_adapter(transport).fetch_tracking("DLH-AWB-1")


class WebhookAdapterTests(CacheCleanTestCase):
    def test_verify_is_header_token_compare_failing_closed(self):
        adapter = make_adapter(FakeTransport([]))
        self.assertTrue(
            adapter.verify_webhook_signature(b"{}", {"X-Delhivery-Token": "whsec-dlh"})
        )
        self.assertFalse(
            adapter.verify_webhook_signature(b"{}", {"x-delhivery-token": "nope"})
        )
        self.assertFalse(adapter.verify_webhook_signature(b"{}", {}))
        unconfigured = make_adapter(FakeTransport([]), webhook_token="")
        self.assertFalse(
            unconfigured.verify_webhook_signature(
                b"{}", {"x-delhivery-token": "whsec-dlh"}
            )
        )
        # Gate audit: an unconfigured token fails closed even when the
        # presented header is absent or empty (never a both-empty match).
        self.assertFalse(unconfigured.verify_webhook_signature(b"{}", {}))
        self.assertFalse(
            unconfigured.verify_webhook_signature(b"{}", {"x-delhivery-token": ""})
        )

    def test_parse_webhook_official_nested_shape(self):
        adapter = make_adapter(FakeTransport([]))
        event = adapter.parse_webhook(
            {
                "Shipment": {
                    "AWB": "DLH-AWB-9",
                    "Status": {
                        "Status": "In Transit",
                        "StatusDateTime": "2019-01-09T17:10:42.767",
                        "StatusLocation": "Chandigarh",
                    },
                }
            }
        )
        self.assertEqual(event.awb, "DLH-AWB-9")
        self.assertEqual(event.status, "in_transit")
        self.assertEqual(event.occurred_at.day, 9)
        self.assertEqual(event.location, "Chandigarh")

    def test_parse_webhook_rejects_non_object(self):
        adapter = make_adapter(FakeTransport([]))
        with self.assertRaises(ShippingProviderRefused):
            adapter.parse_webhook(["not", "a", "dict"])


class WebhookEndpointTests(CacheCleanTestCase):
    URL = "/api/v1/store/shipping/webhooks/delhivery/"

    def setUp(self):
        super().setUp()
        self.provider = dlh_provider()
        self.order = make_order()
        add_item(self.order)
        self.shipment = Shipment.objects.create(
            order=self.order,
            tracking_number="DLH-AWB-9",
            provider=self.provider,
            status="dispatched",
        )
        self.client = APIClient()

    def _payload(self, awb="DLH-AWB-9", label="In Transit"):
        return {
            "Shipment": {
                "AWB": awb,
                "Status": {
                    "Status": label,
                    "StatusDateTime": "2026-01-02T10:00:00.000",
                    "StatusLocation": "Hub",
                },
            }
        }

    def _post(self, payload, token="whsec-dlh"):
        return self.client.post(
            self.URL, data=payload, format="json", HTTP_X_DELHIVERY_TOKEN=token
        )

    def _enabled(self, transport):
        return override_settings(**DLH_SETTINGS, DELHIVERY_TRANSPORT=transport)

    def test_valid_webhook_records_scan_and_syncs_order(self):
        with self._enabled(FakeTransport([])):
            response = self._post(self._payload())
        self.assertEqual(response.status_code, 200)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "in_transit")
        event = ShipmentEvent.objects.get(shipment=self.shipment)
        self.assertEqual(event.from_status, "dispatched")
        self.assertEqual(event.to_status, "in_transit")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "shipped")

    def test_replay_webhook_appends_no_second_event(self):
        with self._enabled(FakeTransport([])):
            self.assertEqual(self._post(self._payload()).status_code, 200)
            self.assertEqual(self._post(self._payload()).status_code, 200)
        self.assertEqual(
            ShipmentEvent.objects.filter(shipment=self.shipment).count(), 1
        )

    def test_unconfigured_token_fails_closed_403_zero_writes(self):
        # Gate audit: adapter enabled but DELHIVERY_WEBHOOK_TOKEN unset —
        # absent and empty presented headers both answer 403, no writes.
        settings_kwargs = dict(DLH_SETTINGS, DELHIVERY_WEBHOOK_TOKEN="")
        with override_settings(
            **settings_kwargs, DELHIVERY_TRANSPORT=FakeTransport([])
        ):
            absent = self.client.post(self.URL, data=self._payload(), format="json")
            empty = self._post(self._payload(), token="")
        self.assertEqual(absent.status_code, 403)
        self.assertEqual(empty.status_code, 403)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "dispatched")
        self.assertEqual(
            ShipmentEvent.objects.filter(shipment=self.shipment).count(), 0
        )

    def test_bad_signature_403_and_no_writes(self):
        with self._enabled(FakeTransport([])):
            response = self._post(self._payload(), token="wrong")
        self.assertEqual(response.status_code, 403)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "dispatched")
        self.assertEqual(
            ShipmentEvent.objects.filter(shipment=self.shipment).count(), 0
        )

    def test_unknown_awb_404_and_nothing_created(self):
        with self._enabled(FakeTransport([])):
            response = self._post(self._payload(awb="DLH-UNKNOWN"))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            Shipment.objects.filter(tracking_number="DLH-UNKNOWN").count(), 0
        )

    def test_awb_under_another_provider_answers_404(self):
        other = ShippingProvider.objects.create(
            code="othercarrier", name="Other", tracking_url_template=""
        )
        foreign = Shipment.objects.create(
            order=self.order,
            tracking_number="DLH-FOREIGN",
            provider=other,
            status="dispatched",
        )
        with self._enabled(FakeTransport([])):
            response = self._post(self._payload(awb="DLH-FOREIGN"))
        self.assertEqual(response.status_code, 404)
        foreign.refresh_from_db()
        self.assertEqual(foreign.status, "dispatched")

    def test_malformed_json_and_unknown_status_400_zero_writes(self):
        with self._enabled(FakeTransport([])):
            malformed = self.client.post(
                self.URL,
                data="{not json",
                content_type="application/json",
                HTTP_X_DELHIVERY_TOKEN="whsec-dlh",
            )
            unknown = self._post(self._payload(label="TELEPORTED"))
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(unknown.status_code, 400)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "dispatched")
        self.assertEqual(
            ShipmentEvent.objects.filter(shipment=self.shipment).count(), 0
        )

    def test_disabled_adapter_answers_404(self):
        with override_settings(SHIPPING_PROVIDER_ADAPTERS=[]):
            response = self._post(self._payload())
        self.assertEqual(response.status_code, 404)

    def test_non_object_json_and_missing_awb_400(self):
        with self._enabled(FakeTransport([])):
            listed = self.client.post(
                self.URL,
                data=[1, 2],
                format="json",
                HTTP_X_DELHIVERY_TOKEN="whsec-dlh",
            )
            no_awb = self._post({"Shipment": {"Status": {"Status": "In Transit"}}})
        self.assertEqual(listed.status_code, 400)
        self.assertEqual(no_awb.status_code, 400)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "dispatched")

    def test_view_passes_raw_body_then_headers_to_verify(self):
        from unittest import mock

        seen = {}
        real_adapter = DelhiveryAdapter(webhook_token="whsec-dlh")

        def spy(raw_body, headers):
            seen["raw_body"] = raw_body
            seen["headers"] = dict(headers)
            return real_adapter.verify_webhook_signature(raw_body, headers)

        spy_adapter = mock.Mock(
            verify_webhook_signature=spy,
            parse_webhook=real_adapter.parse_webhook,
        )
        with override_settings(**DLH_SETTINGS):
            with mock.patch.object(
                shipping_views, "get_adapter_for_code", return_value=spy_adapter
            ):
                response = self._post(self._payload())
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"DLH-AWB-9", seen["raw_body"])
        self.assertEqual(seen["headers"].get("X-Delhivery-Token"), "whsec-dlh")

    def test_manifested_scan_writes_nothing_order_stays_cancellable(self):
        # Pre-pickup: no shipment/order advance (order remains confirmed, so
        # an unpaid COD cancellation is still available to staff).
        with self._enabled(FakeTransport([])):
            response = self._post(self._payload(label="Manifested"))
        self.assertEqual(response.status_code, 400)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, "dispatched")
        self.assertEqual(
            ShipmentEvent.objects.filter(shipment=self.shipment).count(), 0
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "confirmed")


class PollTaskTests(CacheCleanTestCase):
    def test_poll_syncs_delhivery_and_skips_terminal(self):
        provider = dlh_provider()
        order = make_order()
        add_item(order)
        Shipment.objects.create(
            order=order,
            tracking_number="DLH-DONE",
            provider=provider,
            status="delivered",
        )
        live = Shipment.objects.create(
            order=order,
            tracking_number="DLH-LIVE",
            provider=provider,
            status="dispatched",
        )
        transport = FakeTransport([_tracking_body([_scan("In Transit", 2)])])
        with override_settings(**DLH_SETTINGS, DELHIVERY_TRANSPORT=transport):
            appended = poll_shipment_tracking()
        self.assertEqual(appended, 1)
        self.assertEqual(transport.count("/api/v1/packages/json/"), 1)
        live.refresh_from_db()
        self.assertEqual(live.status, "in_transit")


class BookingFallbackTests(CacheCleanTestCase):
    def test_shiprocket_refusal_falls_through_to_delhivery_in_task(self):
        from unittest import mock

        from orders.lifecycle import LifecycleEvent
        from shipping.tasks import book_shipment_task

        ShippingProvider.objects.create(
            code="shiprocket", name="Shiprocket", tracking_url_template=""
        )
        dlh_provider()
        order = make_order()
        add_item(order)
        sr_transport = FakeTransport(
            [
                (200, {"token": "tok-1", "expires_in": 864000}),
                (422, {"message": "bad pin"}),
            ]
        )
        dlh_transport = FakeTransport([CREATE_OK, LABEL_OK, PICKUP_OK])
        settings_kwargs = dict(
            DLH_SETTINGS,
            SHIPPING_PROVIDER_ADAPTERS=[
                "shipping.shiprocket.ShiprocketAdapter",
                "shipping.delhivery.DelhiveryAdapter",
            ],
            SHIPROCKET_EMAIL="api@example.com",
            SHIPROCKET_PASSWORD="secret",
        )
        event = LifecycleEvent(
            event="order.sale_committed",
            order_pk=order.pk,
            gateway_payment_id=None,
            amount_minor=None,
            source="test",
        )
        with override_settings(
            **settings_kwargs,
            SHIPROCKET_TRANSPORT=sr_transport,
            DELHIVERY_TRANSPORT=dlh_transport,
        ):
            with mock.patch.object(book_shipment_task, "delay") as delay:
                book_shipment_on_sale_committed(event)
            shipment = Shipment.objects.get(order=order)
            self.assertEqual(shipment.tracking_number, f"shiprocket-{order.pk}")
            delay.assert_called_once_with(shipment.pk)
            book_shipment_task.run(shipment.pk)
        shipment.refresh_from_db()
        self.assertEqual(shipment.tracking_number, "DLH-AWB-1")
        self.assertEqual(shipment.provider.code, "delhivery")
        self.assertEqual(shipment.provider_order_id, f"delhivery-{order.pk}")


class CheckoutHybridTests(CacheCleanTestCase):
    def setUp(self):
        super().setUp()
        dlh_provider()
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

    def _price(self, dlh_transport=None, sr_transport=None, **overrides):
        from orders.checkout.pricing import _price_delivery

        kwargs = dict(overrides)
        if dlh_transport is not None:
            kwargs["DELHIVERY_TRANSPORT"] = dlh_transport
        if sr_transport is not None:
            kwargs["SHIPROCKET_TRANSPORT"] = sr_transport
        with override_settings(**kwargs):
            return _price_delivery(
                None,
                {"state": "Maharashtra", "pincode": "411001"},
                self.items,
                None,
                Decimal("500.00"),
            )

    def test_disabled_by_default_static_amount_unchanged(self):
        _q, amount, _m, _c, total = self._price(SHIPPING_PROVIDER_ADAPTERS=[])
        self.assertEqual(amount, Decimal("99.00"))
        self.assertEqual(total, Decimal("599.00"))

    def test_delhivery_only_charges_dlh_quote_snapshot(self):
        transport = FakeTransport([SERVICEABLE, QUOTE_OK])
        _q, amount, _m, _c, total = self._price(transport, **DLH_SETTINGS)
        self.assertEqual(amount, Decimal("74.10"))
        self.assertEqual(total, Decimal("574.10"))

    def test_cod_checkout_prices_cod_on_the_wire(self):
        from orders.checkout.pricing import _price_delivery

        transport = FakeTransport([SERVICEABLE, QUOTE_OK])
        with override_settings(**DLH_SETTINGS, DELHIVERY_TRANSPORT=transport):
            _q, amount, _m, _c, _t = _price_delivery(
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
        self.assertEqual(amount, Decimal("74.10"))
        self.assertIn("pt=COD", transport.last("/invoice/charges/")["url"])

    def test_both_enabled_first_success_semantics_untouched(self):
        # Loader order [shiprocket, delhivery]: shiprocket down (500 after
        # login) must fall through to the Delhivery quote, never the static.
        sr_transport = FakeTransport(
            [
                (200, {"token": "tok-1", "expires_in": 864000}),
                (500, {"message": "down"}),
            ]
        )
        dlh_transport = FakeTransport([SERVICEABLE, QUOTE_OK])
        kwargs = dict(
            DLH_SETTINGS,
            SHIPPING_PROVIDER_ADAPTERS=[
                "shipping.shiprocket.ShiprocketAdapter",
                "shipping.delhivery.DelhiveryAdapter",
            ],
            SHIPROCKET_EMAIL="api@example.com",
            SHIPROCKET_PASSWORD="secret",
        )
        ShippingProvider.objects.create(
            code="shiprocket", name="Shiprocket", tracking_url_template=""
        )
        with self.assertLogs("shipping.pricing", level="WARNING"):
            _q, amount, _m, _c, _t = self._price(
                dlh_transport, sr_transport=sr_transport, **kwargs
            )
        self.assertEqual(amount, Decimal("74.10"))


class BootCheckTests(CacheCleanTestCase):
    def test_enabled_without_token_or_client_is_e004(self):
        with override_settings(
            SHIPPING_PROVIDER_ADAPTERS=["shipping.delhivery.DelhiveryAdapter"],
            DELHIVERY_TOKEN="",
            DELHIVERY_CLIENT_NAME="",
        ):
            errors = _shipping_adapter_check(None)
        self.assertEqual([e.id for e in errors], ["shipping.E004"])

    def test_token_only_missing_is_e004(self):
        with override_settings(
            SHIPPING_PROVIDER_ADAPTERS=["shipping.delhivery.DelhiveryAdapter"],
            DELHIVERY_TOKEN="",
            DELHIVERY_CLIENT_NAME="TestClient",
        ):
            errors = _shipping_adapter_check(None)
        self.assertEqual([e.id for e in errors], ["shipping.E004"])

    def test_client_only_missing_is_e004(self):
        with override_settings(
            SHIPPING_PROVIDER_ADAPTERS=["shipping.delhivery.DelhiveryAdapter"],
            DELHIVERY_TOKEN="token-1",
            DELHIVERY_CLIENT_NAME="",
        ):
            errors = _shipping_adapter_check(None)
        self.assertEqual([e.id for e in errors], ["shipping.E004"])

    def test_enabled_with_credentials_is_clean(self):
        with override_settings(
            SHIPPING_PROVIDER_ADAPTERS=["shipping.delhivery.DelhiveryAdapter"],
            DELHIVERY_TOKEN="token-1",
            DELHIVERY_CLIENT_NAME="TestClient",
        ):
            self.assertEqual(_shipping_adapter_check(None), [])

    def test_non_inr_store_is_e005(self):
        with override_settings(
            SHIPPING_PROVIDER_ADAPTERS=["shipping.delhivery.DelhiveryAdapter"],
            DELHIVERY_TOKEN="token-1",
            DELHIVERY_CLIENT_NAME="TestClient",
            DEFAULT_CURRENCY="USD",
        ):
            errors = _shipping_adapter_check(None)
        self.assertEqual([e.id for e in errors], ["shipping.E005"])

    def test_settings_helper_appends_only_when_enabled(self):
        from config.settings import _shipping_adapters_with_shiprocket

        sr = "shipping.shiprocket.ShiprocketAdapter"
        dlh = "shipping.delhivery.DelhiveryAdapter"
        self.assertEqual(_shipping_adapters_with_shiprocket([], False), [])
        self.assertEqual(_shipping_adapters_with_shiprocket([], False, True), [dlh])
        self.assertEqual(_shipping_adapters_with_shiprocket([], True, True), [sr, dlh])
        self.assertEqual(
            _shipping_adapters_with_shiprocket([dlh], True, True), [dlh, sr]
        )
