"""A cash-on-delivery order keeps its units until its lifecycle ends."""

import threading
import time
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection, models, transaction
from django.test import TransactionTestCase, tag
from django.utils import timezone
from rest_framework.test import APIClient

from common.testing import ApiSettings, ApiTestCase
from orders.models import Order
from products.models import (
    Product,
    ProductVariant,
    StockMovement,
    StockReservation,
)
from shipping.lifecycle import append_carrier_scan
from shipping.models import Shipment
from shipping.provider import CarrierScan

HELD = StockReservation.Status.ACTIVE
CONVERTED = StockReservation.Status.CONVERTED
RELEASED = StockReservation.Status.RELEASED
EXPIRED = StockReservation.Status.EXPIRED


def later(minutes=16):
    """The clock ``minutes`` ahead, for every reader of ``timezone.now``."""
    real = timezone.now

    def shifted():
        return real() + timedelta(minutes=minutes)

    return patch.object(timezone, "now", shifted)


def sweep():
    call_command("expire_reservations", verbosity=0)


class _Shop:
    """One unit of one product, and buyers who place real checkouts."""

    def _stock_product(self, stock=1):
        self.product = self.make_product(name="Last Attar", stock=stock)
        self.variant = ProductVariant.objects.get(product=self.product)

    def _buyer_with_cart(self, quantity=1):
        client = APIClient()
        self.seed_session_cart([(self.product, quantity)], client=client)
        return client

    def _place(self, client, method="cod", email="guest@example.com"):
        return self.checkout(client=client, guest_email=email, payment_method=method)

    def _cod_order(self, quantity=1):
        response = self._place(self._buyer_with_cart(quantity))
        self.assertEqual(response.status_code, 201, response.data)
        return Order.objects.get(pk=response.data["id"])

    def _stock(self):
        self.variant.refresh_from_db()
        return self.variant.stock

    def _available(self):
        self.variant.refresh_from_db()
        return self.variant.available_to_sell()

    def _holds(self, order):
        return list(order.stock_reservations.values_list("status", flat=True))


@tag("orders")
class CodHoldTests(_Shop, ApiTestCase):
    def setUp(self):
        self._stock_product()

    def _parcel(self, order, tracking="COD-HOLD-1"):
        models.QuerySet(Order).filter(pk=order.pk).update(status="shipped")
        return Shipment.objects.create(
            order=order,
            tracking_number=tracking,
            carrier="Fake",
            status=Shipment.Status.IN_TRANSIT,
            cod_amount=order.total_amount,
        )

    def _scan(self, parcel, *statuses):
        for status in statuses:
            append_carrier_scan(parcel, CarrierScan(status=status))

    def test_a_cod_order_keeps_its_unit_after_the_prepaid_window(self):
        self._cod_order()
        rival = self._buyer_with_cart()
        with later():
            response = self._place(rival, "prepaid", "rival@example.com")
            sweep()
            self.assertEqual(self._available(), 0)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(Order.objects.count(), 1)

    def test_a_prepaid_hold_still_lapses_and_is_swept(self):
        first = self._place(self._buyer_with_cart(), "prepaid")
        self.assertEqual(first.status_code, 201, first.data)
        order = Order.objects.get()
        hold = order.stock_reservations.get()
        self.assertLess(hold.expires_at, timezone.now() + timedelta(seconds=901))
        rival = self._buyer_with_cart()
        with later():
            sweep()
            response = self._place(rival, "prepaid", "rival@example.com")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self._holds(order), [EXPIRED])

    def test_the_admin_link_in_the_runbook_lists_open_cod_orders(self):
        order = self._cod_order()
        self.client.force_login(
            User.objects.create_superuser("root", "root@example.com", "pw")
        )
        response = self.client.get(
            "/admin/orders/order/?payment_method__exact=cod"
            "&payment_status__exact=cod_pending"
            "&status__in=pending,confirmed,shipped,delivered&o=1"
        )
        self.assertContains(response, order.order_number)

    def test_delivery_takes_the_stock_once_and_converts_the_hold(self):
        order = self._cod_order()
        parcel = self._parcel(order)
        with later():
            self._scan(parcel, "delivered", "delivered", "rto")
        self.assertEqual(self._stock(), 0)
        self.assertEqual(self._holds(order), [CONVERTED])
        self.assertEqual(self._available(), 0)
        self.assertEqual(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.SALE
            ).count(),
            1,
        )

    def test_cancel_frees_the_unit_once(self):
        order = self._cod_order()
        staff = self.make_staff()
        client = APIClient()
        client.force_authenticate(staff)
        for _ in range(2):
            response = client.post(f"/api/v1/admin/orders/{order.pk}/cancel/")
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self._holds(order), [RELEASED])
        self.assertEqual((self._stock(), self._available()), (1, 1))
        sweep()
        self.assertEqual(self._holds(order), [RELEASED])

    def test_refusal_frees_the_unit_once_and_adds_no_stock(self):
        order = self._cod_order()
        parcel = self._parcel(order)
        self._scan(parcel, "rto", "rto")
        sweep()
        self.assertEqual(self._holds(order), [RELEASED])
        self.assertEqual((self._stock(), self._available()), (1, 1))
        self.assertFalse(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.RETURNED
            ).exists()
        )

    def test_a_courier_exception_keeps_the_hold(self):
        order = self._cod_order()
        self._scan(self._parcel(order), "exception")
        with later():
            sweep()
            self.assertEqual(self._available(), 0)
        self.assertEqual(self._holds(order), [HELD])

    def test_refusal_under_qc_takes_the_unit_out_of_stock_once(self):
        order = self._cod_order()
        parcel = self._parcel(order)
        self._scan(parcel, "exception", "rto", "rto")
        sweep()
        self.assertEqual(self._holds(order), [CONVERTED])
        self.assertEqual((self._stock(), self._available()), (0, 0))
        rows = StockMovement.objects.filter(order=order)
        self.assertEqual(
            list(rows.values_list("reason", "delta", "note")),
            [(StockMovement.Reason.CORRECTION, -1, "cod-qc:COD-HOLD-1")],
        )

    def _old_order(self, *, hold=HELD):
        """A COD order as placed before this rule: a TTL hold, long lapsed."""
        order = self._cod_order()
        order.stock_reservations.update(
            status=hold, expires_at=timezone.now() - timedelta(days=2)
        )
        return order

    def test_the_sweep_restores_a_lapsed_cod_hold(self):
        for state in (HELD, EXPIRED):
            with self.subTest(state=state):
                self.variant.stock = 1
                self.variant.save(update_fields=["stock"])
                Order.objects.all().delete()
                order = self._old_order(hold=state)
                self.assertEqual(self._available(), 1)
                with self.assertNoLogs("orders.inventory", level="ERROR"):
                    sweep()
                    sweep()
                self.assertEqual(self._holds(order), [HELD])
                with later(minutes=60 * 24 * 365):
                    self.assertEqual(self._available(), 0)

    def test_the_sweep_leaves_ended_cod_orders_alone(self):
        order = self._old_order(hold=EXPIRED)
        for changes in (
            {"status": "cancelled"},
            {"payment_status": "cod_collected"},
            {"payment_status": "cod_refused"},
            {"payment_method": "prepaid", "payment_status": "pending"},
        ):
            with self.subTest(**changes):
                models.QuerySet(Order).filter(pk=order.pk).update(
                    **{
                        "status": "pending",
                        "payment_method": "cod",
                        "payment_status": "cod_pending",
                        **changes,
                    }
                )
                sweep()
                self.assertEqual(self._holds(order), [EXPIRED])

    def test_restoring_an_oversold_hold_reports_the_later_order(self):
        first = self._old_order()
        second = self._old_order()
        with self.assertLogs("orders.inventory", level="ERROR") as logs:
            sweep()
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn(f"order {second.pk} ", logs.output[0])
        self.assertIn("short by 1", logs.output[0])
        self.assertEqual(self._holds(first) + self._holds(second), [HELD, HELD])


@tag("orders")
@ApiSettings
class CodHoldRaceTests(_Shop, TransactionTestCase):
    reset_sequences = True

    make_product = ApiTestCase.make_product
    make_variant = ApiTestCase.make_variant
    seed_session_cart = ApiTestCase.seed_session_cart
    checkout = ApiTestCase.checkout
    checkout_payload = ApiTestCase.checkout_payload
    client_user_id = ApiTestCase.client_user_id

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("row-lock races are only real on PostgreSQL")
        self._stock_product()

    def _run(self, *calls):
        threads = []
        errors = []

        def wrap(call):
            try:
                call()
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)
            finally:
                connection.close()

        for call in calls:
            threads.append(threading.Thread(target=wrap, args=(call,)))
            threads[-1].start()
        return threads, errors

    def test_one_of_a_cod_and_a_prepaid_buyer_gets_the_last_unit(self):
        buyers = {"cod": self._buyer_with_cart(), "prepaid": self._buyer_with_cart()}
        barrier = threading.Barrier(2)
        results = {}

        def buy(method):
            barrier.wait(timeout=10)
            results[method] = self._place(
                buyers[method], method, f"{method}@example.com"
            ).status_code

        threads, errors = self._run(lambda: buy("cod"), lambda: buy("prepaid"))
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results.values()), [201, 409], results)
        self.assertEqual(Order.objects.count(), 1)

    def test_the_restore_waits_for_a_cancel_and_leaves_its_order_alone(self):
        order = self._cod_order()
        order.stock_reservations.update(
            status=EXPIRED, expires_at=timezone.now() - timedelta(days=2)
        )
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            threads, errors = self._run(sweep)
            self._await_lock_waiter()
            locked.status = "cancelled"
            locked.save(update_fields=["status"])
        threads[0].join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(self._holds(order), [EXPIRED])

    def test_the_restore_waits_for_a_checkout_holding_the_product(self):
        order = self._cod_order()
        order.stock_reservations.update(
            status=EXPIRED, expires_at=timezone.now() - timedelta(days=2)
        )
        with transaction.atomic():
            Product.objects.select_for_update(no_key=True).get(pk=self.product.pk)
            threads, errors = self._run(sweep)
            self._await_lock_waiter()
            self.assertEqual(self._holds(order), [EXPIRED])
        threads[0].join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(self._holds(order), [HELD])

    def _await_lock_waiter(self):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_locks WHERE NOT granted")
                if cursor.fetchone()[0]:
                    return
            time.sleep(0.02)
        self.fail("the sweep never waited for the order lock")
