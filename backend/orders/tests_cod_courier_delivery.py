"""A courier's word on an unpaid COD order takes the steps staff had not taken."""

import threading
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection, models
from django.test import Client, TransactionTestCase, override_settings, tag
from rest_framework.test import APIClient

from common.models import AuditEvent, NotificationIntent
from common.testing import ApiSettings, ApiTestCase
from orders.models import Order, OrderStatusEvent
from orders.tests_cod_hand_delivery import _parcel_form, _said, _ship
from orders.tests_cod_holds import _Shop
from products.models import StockMovement, StockReservation
from shipping.admin import ShipmentAdmin
from shipping.lifecycle import append_carrier_scan, sync_shipment_tracking
from shipping.models import Shipment
from shipping.provider import CarrierScan

CONVERTED = StockReservation.Status.CONVERTED
STEPS = [("pending", "confirmed"), ("confirmed", "shipped"), ("shipped", "delivered")]


class _Polled:
    def __init__(self, *statuses):
        self.scans = [CarrierScan(status=status) for status in statuses]

    def fetch_tracking(self, awb):
        return self.scans


def _parcel(order, tracking="P-1", status="label_created", cod=True):
    return Shipment.objects.create(
        order=order,
        tracking_number=f"{tracking}-{order.pk}",
        carrier="Own rider",
        status=status,
        cod_amount=order.total_amount if cod else None,
    )


def _steps(order):
    return list(
        OrderStatusEvent.objects.filter(order=order, from_status__isnull=False)
        .exclude(from_status=models.F("to_status"))
        .order_by("pk")
        .values_list("from_status", "to_status")
    )


def _mails(order):
    return sorted(
        NotificationIntent.objects.filter(
            event_type__in=["order.shipped", "order.delivered"]
        ).values_list("event_type", flat=True)
    )


def _sales(order):
    return list(
        StockMovement.objects.filter(
            order=order, reason=StockMovement.Reason.SALE
        ).values_list("delta", flat=True)
    )


def _state(order):
    order.refresh_from_db()
    return order.status, order.payment_status


@tag("orders")
@override_settings(COD_ENABLED=True)
class CodCourierDeliveryTests(_Shop, ApiTestCase):
    def setUp(self):
        self._stock_product(stock=5)

    def _unconfirmed(self, status="pending"):
        order = self._cod_order()
        models.QuerySet(Order).filter(pk=order.pk).update(status=status)
        order.refresh_from_db()
        return order

    def _assert_delivered_once(self, order):
        self.assertEqual(_state(order), ("delivered", "cod_collected"))
        self.assertIsNotNone(order.shipped_at)
        self.assertIsNotNone(order.delivered_at)
        self.assertEqual(order.fulfilment_status, "fulfilled")
        self.assertEqual(_sales(order), [-1])
        self.assertEqual(self._stock(), 4)
        self.assertEqual(self._holds(order), [CONVERTED])

    def test_a_webhook_delivery_takes_every_missing_step_and_mails_once(self):
        order = self._unconfirmed()
        parcel = _parcel(order)
        for status in ("delivered", "delivered", "in_transit", "rto"):
            append_carrier_scan(parcel, CarrierScan(status=status))
        self._assert_delivered_once(order)
        self.assertEqual(_steps(order), STEPS)
        self.assertEqual(
            list(
                AuditEvent.objects.filter(order=order, category="order")
                .exclude(event_type="order.created")
                .order_by("pk")
                .values_list("event_type", flat=True)
            ),
            ["order.fulfilled", "order.shipped", "order.delivered"],
        )
        self.assertEqual(_mails(order), ["order.delivered"])

    def test_a_delivery_after_an_exception_takes_the_missing_steps(self):
        order = self._unconfirmed()
        parcel = _parcel(order, status="exception")
        append_carrier_scan(parcel, CarrierScan(status="delivered"))
        self._assert_delivered_once(order)
        self.assertEqual(_steps(order), STEPS)
        self.assertEqual(_mails(order), ["order.delivered"])

    def test_a_polled_history_mails_only_the_delivery(self):
        for history in (
            ("delivered",),
            ("picked_up", "in_transit", "delivered"),
        ):
            with self.subTest(history=history):
                Order.objects.all().delete()
                NotificationIntent.objects.all().delete()
                self.variant.stock = 5
                self.variant.save(update_fields=["stock"])
                order = self._unconfirmed()
                parcel = _parcel(order)
                sync_shipment_tracking(parcel, _Polled(*history))
                sync_shipment_tracking(parcel, _Polled(*history))
                self._assert_delivered_once(order)
                self.assertEqual(_steps(order), STEPS)
                self.assertEqual(_mails(order), ["order.delivered"])

    def test_an_in_transit_scan_ships_an_unconfirmed_order_without_the_cash(self):
        order = self._unconfirmed()
        append_carrier_scan(_parcel(order), CarrierScan(status="in_transit"))
        self.assertEqual(_state(order), ("shipped", "cod_pending"))
        self.assertEqual(_steps(order), STEPS[:2])
        self.assertEqual(_mails(order), ["order.shipped"])
        self.assertEqual(self._stock(), 5)

    def test_a_split_order_waits_for_every_parcel(self):
        order = self._unconfirmed()
        money = _parcel(order, "COD")
        other = _parcel(order, "PLAIN", cod=False)
        append_carrier_scan(money, CarrierScan(status="delivered"))
        self.assertEqual(_state(order), ("shipped", "cod_collected"))
        self.assertEqual(order.fulfilment_status, "partially_fulfilled")
        self.assertEqual(_mails(order), ["order.shipped"])
        append_carrier_scan(other, CarrierScan(status="delivered"))
        self._assert_delivered_once(order)
        self.assertEqual(_steps(order), STEPS)

    def test_a_cancelled_order_is_never_walked(self):
        order = self._unconfirmed("cancelled")
        append_carrier_scan(_parcel(order), CarrierScan(status="delivered"))
        self.assertEqual(_state(order), ("cancelled", "cod_pending"))
        self.assertEqual(_steps(order), [])
        self.assertEqual(self._stock(), 5)

    def test_an_order_that_cannot_ship_records_no_cash(self):
        order = self._unconfirmed()
        order.items.all().delete()
        append_carrier_scan(_parcel(order), CarrierScan(status="delivered"))
        self.assertEqual(_state(order), ("pending", "cod_pending"))
        self.assertEqual(_steps(order), [])

    def test_short_stock_is_written_to_the_audit_trail(self):
        order = self._unconfirmed()
        parcel = _parcel(order)
        self.variant.stock = 0
        self.variant.save(update_fields=["stock"])
        with self.assertLogs("shipping.lifecycle", "ERROR"):
            append_carrier_scan(parcel, CarrierScan(status="delivered"))
        self.assertEqual(_state(order), ("delivered", "cod_collected"))
        event = AuditEvent.objects.get(order=order, event_type="order.stock_not_taken")
        self.assertEqual(event.detail["stock_not_taken"], ["Last Attar"])

    def test_two_cash_parcels_marked_by_hand_record_nothing(self):
        self.client.force_login(
            User.objects.create_superuser("root", "root@example.com", "pw")
        )
        order = _ship(self._cod_order())
        first = _parcel(order, "A", "in_transit")
        second = _parcel(order, "B", "in_transit")
        with self.assertLogs("shipping.lifecycle", "ERROR"):
            early = _parcel_form(self.client, order, parcel=first)
            last = _parcel_form(self.client, order, parcel=second)
        self.assertEqual(_state(order), ("delivered", "cod_pending"))
        self.assertEqual((_sales(order), self._stock()), ([], 5))
        for response in (early, last):
            self.assertIn("more than one cash-on-delivery parcel", _said(response))

    def test_a_returned_parcel_cannot_be_marked_delivered_by_hand(self):
        self.client.force_login(
            User.objects.create_superuser("root", "root@example.com", "pw")
        )
        for cod in (True, False):
            with self.subTest(cod=cod):
                order = _ship(self._cod_order())
                if not cod:
                    models.QuerySet(Order).filter(pk=order.pk).update(
                        payment_method="prepaid", payment_status="captured"
                    )
                parcel = _parcel(order, status="in_transit", cod=cod)
                append_carrier_scan(parcel, CarrierScan(status="rto"))
                parcel.refresh_from_db()
                before = (_state(order), self._stock())
                response = _parcel_form(self.client, order, parcel=parcel)
                self.assertContains(response, "was returned undelivered")
                parcel.refresh_from_db()
                self.assertEqual(parcel.status, "exception")
                self.assertEqual((_state(order), self._stock()), before)


@tag("orders")
@ApiSettings
@override_settings(COD_ENABLED=True)
class CodCourierRaceTests(_Shop, TransactionTestCase):
    make_product = ApiTestCase.make_product
    make_variant = ApiTestCase.make_variant
    make_staff = ApiTestCase.make_staff
    seed_session_cart = ApiTestCase.seed_session_cart
    checkout = ApiTestCase.checkout
    checkout_payload = ApiTestCase.checkout_payload
    client_user_id = ApiTestCase.client_user_id

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("row-lock races are only real on PostgreSQL")
        self.staff = User.objects.create_superuser("root", "root@example.com", "pw")

    def _race(self, *calls):
        barrier = threading.Barrier(len(calls))
        errors = []

        def run(call):
            try:
                barrier.wait(10)
                call()
            except Exception as exc:
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(call,)) for call in calls]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])

    def _api(self, order, action):
        client = APIClient()
        client.force_authenticate(self.staff)
        return client.post(f"/api/v1/admin/orders/{order.pk}/{action}/")

    def _setup(self, name):
        self.product = self.make_product(name=name, stock=9)
        order = self._cod_order()
        models.QuerySet(Order).filter(pk=order.pk).update(status="pending")
        return order, _parcel(order)

    def test_a_delivery_racing_a_staff_cancel_or_confirm_settles_one_way(self):
        for attempt in range(6):
            for action in ("cancel", "fulfill"):
                with self.subTest(action=action, attempt=attempt):
                    self._assert_settles_one_way(action, f"{action}-{attempt}")

    def _assert_settles_one_way(self, action, name):
        order, parcel = self._setup(name)
        answers = []
        self._race(
            lambda: append_carrier_scan(parcel, CarrierScan(status="delivered")),
            lambda: answers.append(self._api(order, action).status_code),
        )
        state = _state(order)
        if action == "cancel" and answers == [200]:
            self.assertEqual(state, ("cancelled", "cod_pending"))
            self.assertEqual(_sales(order), [])
        else:
            self.assertEqual(state, ("delivered", "cod_collected"))
            self.assertEqual((_sales(order), _steps(order)), ([-1], STEPS))

    def test_a_webhook_and_a_poll_of_one_delivery_count_once(self):
        order, parcel = self._setup("twice")
        self._race(
            lambda: append_carrier_scan(parcel, CarrierScan(status="delivered")),
            lambda: sync_shipment_tracking(
                Shipment.objects.get(pk=parcel.pk), _Polled("delivered")
            ),
        )
        self.assertEqual(_state(order), ("delivered", "cod_collected"))
        self.assertEqual((_sales(order), _steps(order)), ([-1], STEPS))

    def test_a_return_scan_cannot_slip_past_a_hand_delivery(self):
        self.product = self.make_product(name="Race", stock=9)
        order = _ship(self._cod_order())
        parcel = _parcel(order, status="in_transit")
        admin = Client()
        admin.force_login(self.staff)
        scanned = threading.Event()

        def scan():
            try:
                append_carrier_scan(parcel, CarrierScan(status="rto"))
            finally:
                scanned.set()
                connection.close()

        returned = threading.Thread(target=scan)
        real = ShipmentAdmin.save_model

        def save_after_the_scan_tried(*args):
            # The form has been validated; its save has not started.
            returned.start()
            scanned.wait(3)
            return real(*args)

        with patch.object(ShipmentAdmin, "save_model", save_after_the_scan_tried):
            _parcel_form(admin, order, parcel=parcel)
        returned.join(30)
        parcel.refresh_from_db()
        self.assertEqual(parcel.status, "delivered")
        self.assertEqual(_state(order), ("delivered", "cod_collected"))
