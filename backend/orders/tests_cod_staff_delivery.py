"""What staff see when a COD delivery cannot, or must not yet, be recorded."""

import threading
from contextlib import contextmanager
from unittest.mock import patch

from django.contrib import messages
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.db import connection, models, transaction
from django.test import Client, TransactionTestCase, override_settings, tag

from common.testing import ApiSettings, ApiTestCase
from orders.models import Order
from orders.tests_cod_hand_delivery import (
    CHANGELIST,
    _bulk,
    _change_form,
    _fulfil,
    _grid,
    _parcel_form,
    _ship,
)
from orders.tests_cod_holds import _Shop
from products.models import Product, StockMovement
from shipping import lifecycle
from shipping.fake import FakeShippingAdapter
from shipping.models import Shipment, ShipmentEvent, ShippingProvider

REFUSAL = "confirm the order and mark it shipped before marking a parcel delivered"


def _state(order):
    order.refresh_from_db()
    return (
        order.status,
        order.payment_status,
        list(order.shipments.values_list("status", flat=True)),
        ShipmentEvent.objects.filter(shipment__order=order).count(),
        StockMovement.objects.filter(order=order).count(),
        list(order.stock_reservations.values_list("status", flat=True)),
    )


def _parcel(order, status="in_transit", **fields):
    return Shipment.objects.create(
        order=order,
        tracking_number=f"S-{order.pk}",
        carrier="Own rider",
        status=status,
        cod_amount=order.total_amount,
        **fields,
    )


@tag("orders")
@override_settings(COD_ENABLED=True)
class CodUnshippedParcelTests(_Shop, ApiTestCase):
    def setUp(self):
        self._stock_product(stock=5)
        self.client.force_login(
            User.objects.create_superuser("root", "root@example.com", "pw")
        )

    def _unshipped(self, status):
        order = self._cod_order()
        models.QuerySet(Order).filter(pk=order.pk).update(status=status)
        return order

    def _assert_refused(self, response):
        self.assertContains(response, REFUSAL)
        self.assertEqual(response.redirect_chain, [])

    def test_the_parcel_form_refuses_delivered_before_the_order_has_shipped(self):
        for status in ("pending", "confirmed"):
            with self.subTest(status=status):
                order = self._unshipped(status)
                parcel = _parcel(order, status="label_created")
                before = _state(order)
                self._assert_refused(_parcel_form(self.client, order, parcel=parcel))
                self.assertEqual(_state(order), before)

    def test_a_parcel_cannot_be_added_as_delivered_before_shipping(self):
        order = self._unshipped("confirmed")
        before = _state(order)
        self._assert_refused(_parcel_form(self.client, order))
        self.assertEqual(_state(order), before)
        self.assertFalse(Shipment.objects.exists())

    def test_a_cancelled_orders_parcel_may_still_be_marked_delivered(self):
        order = self._unshipped("cancelled")
        parcel = _parcel(order)
        _parcel_form(self.client, order, parcel=parcel)
        parcel.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(
            (parcel.status, order.status, order.payment_status),
            ("delivered", "cancelled", "cod_pending"),
        )

    def test_a_delivered_parcel_on_an_unshipped_order_can_still_be_edited(self):
        order = self._unshipped("confirmed")
        parcel = _parcel(order, status="delivered")
        parcel.internal_note = "Signed by the neighbour"
        response = _parcel_form(self.client, order, parcel=parcel)
        self.assertNotContains(response, REFUSAL)
        parcel.refresh_from_db()
        self.assertEqual(parcel.internal_note, "Signed by the neighbour")

    def test_the_parcel_can_still_be_dispatched_and_then_delivered(self):
        order = self._unshipped("confirmed")
        parcel = _parcel(order, status="label_created")
        _parcel_form(self.client, order, status="dispatched", parcel=parcel)
        _parcel_form(self.client, order, parcel=parcel)
        order.refresh_from_db()
        self.assertEqual(
            (order.status, order.payment_status), ("delivered", "cod_collected")
        )


@tag("orders")
@override_settings(COD_ENABLED=True)
class CodStaffCancelTests(_Shop, ApiTestCase):
    def test_a_carrier_crash_neither_fails_the_save_nor_skips_a_parcel(self):
        self._stock_product(stock=5)
        self.client.force_login(
            User.objects.create_superuser("root", "root@example.com", "pw")
        )
        order = self._cod_order()
        models.QuerySet(Order).filter(pk=order.pk).update(status="pending")
        for tracking in ("X-1", "X-2"):
            Shipment.objects.create(
                order=order, tracking_number=tracking, carrier="Own rider"
            )
        with (
            patch.object(
                lifecycle,
                "cancel_shipment_booking",
                side_effect=RuntimeError("carrier down"),
            ) as cancel,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = _change_form(self.client, order, status="cancelled")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(cancel.call_count, 2)


@tag("orders")
@ApiSettings
@override_settings(
    COD_ENABLED=True,
    SHIPPING_PROVIDER_ADAPTERS=["shipping.fake.FakeShippingAdapter"],
)
class CodStaffLockTests(_Shop, TransactionTestCase):
    make_product = ApiTestCase.make_product
    make_variant = ApiTestCase.make_variant
    make_staff = ApiTestCase.make_staff
    seed_session_cart = ApiTestCase.seed_session_cart
    checkout = ApiTestCase.checkout
    checkout_payload = ApiTestCase.checkout_payload
    client_user_id = ApiTestCase.client_user_id

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("row locks are only real on PostgreSQL")
        cache.clear()
        # Superuser for the admin pages, admin role for the API.
        self.staff = self.make_staff()
        self.staff.is_superuser = True
        self.staff.save(update_fields=["is_superuser"])
        self.client = Client()
        self.client.force_login(self.staff)

    def _order(self, name="Last Attar"):
        self.product = self.make_product(name=name, stock=9)
        return _ship(self._cod_order())

    @contextmanager
    def _product_held(self, product):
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

    def _assert_fails_whole(self, route, *orders, busy):
        before = [_state(order) for order in orders]
        with self._product_held(busy):
            response = route()
        self.assertIn(response.status_code, (409, 503))
        self.assertNotIn(
            messages.SUCCESS, [m.level for m in get_messages(response.wsgi_request)]
        )
        self.assertEqual([_state(order) for order in orders], before)

    def test_a_bulk_action_on_a_busy_product_delivers_nothing(self):
        first = self._order("First")
        second = self._order("Second")
        self._assert_fails_whole(
            lambda: _bulk(self.client, first, second),
            first,
            second,
            busy=self.product,
        )

    def test_a_grid_save_on_a_busy_product_delivers_nothing(self):
        first = self._order("First")
        second = self._order("Second")
        self._assert_fails_whole(
            lambda: _grid(self.client, first, second),
            first,
            second,
            busy=self.product,
        )

    def test_the_order_form_on_a_busy_product_delivers_nothing(self):
        order = self._order()
        self._assert_fails_whole(
            lambda: _change_form(self.client, order), order, busy=self.product
        )

    def test_the_fulfil_api_on_a_busy_product_delivers_nothing(self):
        order = self._order()
        self._assert_fails_whole(
            lambda: _fulfil(self.staff, order), order, busy=self.product
        )

    def test_the_parcel_form_on_a_busy_product_delivers_nothing(self):
        order = self._order()
        parcel = _parcel(order)
        self._assert_fails_whole(
            lambda: _parcel_form(self.client, order, parcel=parcel),
            order,
            busy=self.product,
        )

    def test_a_mixed_grid_save_calls_the_carrier_with_no_stock_lock_held(self):
        self.product = self.make_product(name="Returned", stock=9)
        cancelled = self._cod_order()
        models.QuerySet(Order).filter(pk=cancelled.pk).update(status="pending")
        provider, _ = ShippingProvider.objects.get_or_create(
            code="fake", defaults={"name": "Fake", "is_active": True}
        )
        _parcel(cancelled, status="label_created", provider=provider)
        delivered = self._order("Delivered")
        buyer = self._buyer_with_cart()
        bought = []

        def buy():
            try:
                bought.append(self._place(buyer, email="h@example.com").status_code)
            finally:
                connection.close()

        def slow_failing_carrier(adapter, awb):
            checkout = threading.Thread(target=buy)
            checkout.start()
            checkout.join(30)
            raise RuntimeError("carrier down")

        data = {
            "form-TOTAL_FORMS": "2",
            "form-INITIAL_FORMS": "2",
            "form-MIN_NUM_FORMS": "0",
            "form-MAX_NUM_FORMS": "1000",
            "_save": "Save",
            "form-0-id": str(delivered.pk),
            "form-0-status": "delivered",
            "form-1-id": str(cancelled.pk),
            "form-1-status": "cancelled",
        }
        with (
            patch.object(FakeShippingAdapter, "cancel_shipment", slow_failing_carrier),
            self.assertLogs("shipping.lifecycle", "ERROR") as logs,
        ):
            response = self.client.post(CHANGELIST, data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(bought, [201])
        self.assertIn("Carrier cancellation failed", "\n".join(logs.output))
        self.assertEqual(_state(cancelled)[0], "cancelled")
        self.assertEqual(_state(delivered)[1], "cod_collected")
