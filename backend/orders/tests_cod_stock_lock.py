"""A busy stock row never costs a cash-on-delivery order its stock movement."""

import threading
import time
from contextlib import contextmanager
from unittest.mock import patch

from django.core.cache import cache
from django.db import OperationalError, connection, models, transaction
from django.test import TransactionTestCase, override_settings, tag
from rest_framework.test import APIClient

from common.testing import ApiSettings, ApiTestCase
from orders.models import Coupon, Order
from products.models import (
    Product,
    ProductVariant,
    StockMovement,
    StockReservation,
)
from shipping.lifecycle import append_carrier_scan, lock_for_cod_delivery
from shipping.models import Shipment, ShippingProvider
from shipping.provider import CarrierScan
from shipping.tasks import poll_shipment_tracking

WEBHOOK = "/api/v1/store/shipping/webhooks/shiprocket/"


class _NoCarrierCalls:
    def request(self, *args, **kwargs):
        raise AssertionError("no carrier calls")


@tag("orders")
@ApiSettings
@override_settings(
    COD_ENABLED=True,
    SHIPPING_PROVIDER_ADAPTERS=[
        "shipping.shiprocket.ShiprocketAdapter",
        "shipping.fake.FakeShippingAdapter",
    ],
    SHIPROCKET_EMAIL="a@example.com",
    SHIPROCKET_PASSWORD="x",
    SHIPROCKET_WEBHOOK_TOKEN="whsec",
    SHIPROCKET_TRANSPORT=_NoCarrierCalls(),
    SHIPPING_PICKUP_ADDRESS={"pincode": "400001"},
)
class CodStockLockTests(TransactionTestCase):
    make_coupon = ApiTestCase.make_coupon
    make_product = ApiTestCase.make_product
    make_variant = ApiTestCase.make_variant
    seed_session_cart = ApiTestCase.seed_session_cart
    checkout = ApiTestCase.checkout
    checkout_payload = ApiTestCase.checkout_payload
    client_user_id = ApiTestCase.client_user_id

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("row locks are only real on PostgreSQL")
        cache.clear()
        self.product = self.make_product(name="Last Attar", stock=1)

    def _parcel(self, *products, code="shiprocket", **payload):
        products = products or (self.product,)
        client = APIClient()
        self.seed_session_cart([(product, 1) for product in products], client=client)
        response = self.checkout(
            client=client,
            guest_email="g@example.com",
            payment_method="cod",
            **payload,
        )
        self.assertEqual(response.status_code, 201, response.data)
        order = Order.objects.get(pk=response.data["id"])
        models.QuerySet(Order).filter(pk=order.pk).update(status="shipped")
        provider, _ = ShippingProvider.objects.get_or_create(
            code=code, defaults={"name": code, "is_active": True}
        )
        return Shipment.objects.create(
            order=order,
            tracking_number="COD-LOCK-1",
            carrier=code,
            provider=provider,
            status=Shipment.Status.IN_TRANSIT,
            cod_amount=order.total_amount,
        )

    def _post(self, current_status):
        return APIClient().post(
            WEBHOOK,
            {
                "awb": "COD-LOCK-1",
                "current_status": current_status,
                "current_timestamp": "23 05 2023 11:43:52",
            },
            format="json",
            HTTP_X_API_KEY="whsec",
        )

    @contextmanager
    def _product_held(self, product=None):
        """Another connection holds the product row for the whole block."""
        product = product or self.product
        held, release = threading.Event(), threading.Event()

        def hold():
            try:
                with transaction.atomic():
                    Product.objects.select_for_update(no_key=True).get(pk=product.pk)
                    held.set()
                    release.wait(30)
            finally:
                connection.close()

        thread = threading.Thread(target=hold)
        thread.start()
        try:
            self.assertTrue(held.wait(10))
            yield
        finally:
            release.set()
            thread.join(30)

    def _state(self, parcel):
        parcel.refresh_from_db()
        order = Order.objects.get(pk=parcel.order_id)
        variant = ProductVariant.objects.get(product=self.product)
        return {
            "parcel": parcel.status,
            "events": parcel.events.count(),
            "order": order.status,
            "payment": order.payment_status,
            "stock": variant.stock,
            "available": variant.available_to_sell(),
            "movements": list(
                StockMovement.objects.filter(order=order).values_list("reason", "delta")
            ),
            "holds": list(order.stock_reservations.values_list("status", flat=True)),
        }

    def _untouched(self, parcel_status="in_transit"):
        return {
            "parcel": parcel_status,
            "events": 0 if parcel_status == "in_transit" else 1,
            "order": "shipped",
            "payment": "cod_pending",
            "stock": 1,
            "available": 0,
            "movements": [],
            "holds": [StockReservation.Status.ACTIVE],
        }

    def _assert_collected(self, parcel):
        state = self._state(parcel)
        self.assertEqual(state["payment"], "cod_collected")
        self.assertEqual(state["order"], "delivered")
        self.assertEqual(state["stock"], 0)
        self.assertEqual(state["movements"], [("sale", -1)])
        self.assertEqual(state["holds"], [StockReservation.Status.CONVERTED])

    def test_a_delivered_webhook_on_a_busy_product_writes_nothing_until_resent(self):
        parcel = self._parcel()
        with self._product_held():
            response = self._post("DELIVERED")
        self.assertEqual(response.status_code, 503)
        self.assertIn("Retry-After", response)
        self.assertEqual(self._state(parcel), self._untouched())
        self.assertEqual(self._post("DELIVERED").status_code, 200)
        self._assert_collected(parcel)

    def test_a_held_return_on_a_busy_product_writes_nothing_until_resent(self):
        parcel = self._parcel()
        append_carrier_scan(parcel, CarrierScan(status="exception"))
        with self._product_held():
            response = self._post("RTO DELIVERED")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self._state(parcel), self._untouched("exception"))
        self.assertEqual(self._post("RTO DELIVERED").status_code, 200)
        state = self._state(parcel)
        self.assertEqual(state["payment"], "cod_refused")
        self.assertEqual(state["stock"], 0)
        self.assertEqual(state["movements"], [("correction", -1)])
        self.assertEqual(state["holds"], [StockReservation.Status.CONVERTED])

    def test_the_poll_collects_on_the_tick_after_a_busy_product(self):
        parcel = self._parcel(code="fake")
        with self._product_held(), self.assertLogs("shipping.tasks", "ERROR"):
            self.assertEqual(poll_shipment_tracking(), 0)
        self.assertEqual(self._state(parcel), self._untouched())
        self.assertEqual(poll_shipment_tracking(), 1)
        self._assert_collected(parcel)

    def test_a_database_error_from_the_stock_write_rolls_the_scan_back(self):
        parcel = self._parcel()
        with (
            patch.object(Product, "adjust_stock", side_effect=OperationalError("x")),
            self.assertRaises(OperationalError),
        ):
            append_carrier_scan(parcel, CarrierScan(status="delivered"))
        self.assertEqual(self._state(parcel), self._untouched())

    def test_a_delivery_with_no_stock_left_is_still_accepted_and_logged(self):
        parcel = self._parcel()
        ProductVariant.objects.filter(product=self.product).update(stock=0)
        with self.assertLogs("shipping.lifecycle", "ERROR") as logs:
            self.assertEqual(self._post("DELIVERED").status_code, 200)
        self.assertIn("stock needs review", logs.output[0])
        state = self._state(parcel)
        self.assertEqual(state["payment"], "cod_collected")
        self.assertEqual(state["movements"], [])

    def test_every_product_is_locked_before_any_variant(self):
        second = self.make_product(name="Second Attar", stock=1)
        parcel = self._parcel(self.product, second)
        self._assert_locks_products_first(parcel, "delivered", second)

    def test_a_held_return_locks_every_product_before_any_variant(self):
        second = self.make_product(name="Second Attar", stock=1)
        parcel = self._parcel(self.product, second)
        append_carrier_scan(parcel, CarrierScan(status="exception"))
        self._assert_locks_products_first(parcel, "rto", second)

    def test_the_collection_lock_pass_takes_the_coupon(self):
        coupon = self.make_coupon()
        parcel = self._parcel(coupon_code=coupon.code)
        refused = []

        def take():
            try:
                with transaction.atomic():
                    Coupon.objects.select_for_update(nowait=True).get(pk=coupon.pk)
            except OperationalError:
                refused.append(True)
            finally:
                connection.close()

        with transaction.atomic():
            lock_for_cod_delivery([Order.objects.get(pk=parcel.order_id)])
            thread = threading.Thread(target=take)
            thread.start()
            thread.join(30)
        self.assertEqual(refused, [True])

    def _assert_locks_products_first(self, parcel, status, last_product):
        errors = []

        def scan():
            try:
                append_carrier_scan(parcel, CarrierScan(status=status))
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)
            finally:
                connection.close()

        thread = threading.Thread(target=scan)
        with transaction.atomic():
            Product.objects.select_for_update(no_key=True).get(pk=last_product.pk)
            thread.start()
            self._await_lock_waiter()
            ProductVariant.objects.select_for_update(no_key=True, nowait=True).get(
                product=self.product
            )
        thread.join(30)
        self.assertEqual(errors, [])

    def _await_lock_waiter(self):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_locks WHERE NOT granted")
                if cursor.fetchone()[0]:
                    return
        self.fail("nothing waited for the held row")
