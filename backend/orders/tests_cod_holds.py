"""A cash-on-delivery order keeps its units until its lifecycle ends."""

import threading
import time
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection, models, transaction
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient

from common.testing import ApiSettings, ApiTestCase
from orders.models import Order, OrderItem
from orders.views.checkout import _mint_order_reservations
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
@override_settings(COD_ENABLED=True)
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
            "&status__in=pending,confirmed,shipped&o=1"
        )
        self.assertContains(response, order.order_number)

    def test_delivery_takes_the_stock_once_and_converts_the_hold(self):
        order = self._cod_order()
        self.make_variant(product=self.product, name="Other", stock=5)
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

    def test_two_variants_of_one_product_are_each_taken_once(self):
        order = self._cod_order()
        other = self.make_variant(product=self.product, name="Other", stock=5)
        OrderItem.objects.create(
            order=order,
            product=self.product,
            variant=other,
            product_name=self.product.name,
            price=self.product.price,
            quantity=2,
            subtotal=self.product.price * 2,
        )
        self._scan(self._parcel(order), "delivered")
        other.refresh_from_db()
        self.assertEqual((self._stock(), other.stock), (0, 3))

    def test_two_products_without_variants_are_each_taken_once(self):
        order = self._cod_order()
        other = self.make_product(name="Second Attar", stock=5)
        OrderItem.objects.create(
            order=order,
            product=other,
            product_name=other.name,
            price=other.price,
            quantity=2,
            subtotal=other.price * 2,
        )
        order.items.update(variant=None)
        order.stock_reservations.update(variant=None)
        ProductVariant.objects.all().delete()
        self._scan(self._parcel(order), "delivered")
        self.product.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((self.product.stock, other.stock), (0, 3))

    def test_a_delivery_marked_by_hand_keeps_the_unit_unsellable(self):
        order = self._cod_order()
        for status in ("confirmed", "shipped", "delivered"):
            order.status = status
            order.save(update_fields=["status"])
        sweep()
        self.assertEqual(self._holds(order), [HELD])
        self.assertEqual((self._stock(), self._available()), (1, 0))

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

    def test_another_orders_sale_does_not_cancel_the_qc_write_off(self):
        self.variant.stock = 2
        self.variant.save(update_fields=["stock"])
        delivered = self._cod_order()
        self._scan(self._parcel(delivered, "COD-SOLD"), "delivered")
        refused = self._cod_order()
        self._scan(self._parcel(refused), "exception", "rto")
        self.assertEqual(self._stock(), 0)

    def test_a_qc_write_off_with_no_stock_logs_it_and_ends_the_hold(self):
        order = self._cod_order()
        parcel = self._parcel(order)
        self.variant.stock = 0
        self.variant.save(update_fields=["stock"])
        with self.assertLogs("shipping.lifecycle", level="ERROR") as logs:
            self._scan(parcel, "exception", "rto")
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [
                f"COD stock decrement failed for order {order.pk} (shipment "
                f"COD-HOLD-1, product {self.product.pk} variant {self.variant.pk}); "
                "the scan stands, stock needs review"
            ],
        )
        self.assertEqual(self._holds(order), [CONVERTED])

    def test_a_retried_mint_keeps_the_cod_expiry_and_the_hold(self):
        order = self._cod_order()
        lines = list(order.items.all())
        buyer = self.make_user("retry-buyer")
        for variant in (None, self.variant):
            with self.subTest(stored_variant=variant):
                order.stock_reservations.update(
                    variant=variant, status=EXPIRED, expires_at=timezone.now()
                )
                _mint_order_reservations(order, lines, buyer)
                hold = order.stock_reservations.get()
                self.assertEqual(
                    (hold.variant, hold.quantity, hold.status, hold.expires_at),
                    (self.variant, 1, HELD, StockReservation.ORDER_LIFETIME_EXPIRY),
                )
        order.stock_reservations.all().delete()
        _mint_order_reservations(order, lines, buyer)
        hold = order.stock_reservations.get()
        self.assertEqual(
            (hold.owner, hold.variant, hold.quantity, hold.expires_at),
            (buyer, self.variant, 1, StockReservation.ORDER_LIFETIME_EXPIRY),
        )

    def _old_order(self, *, hold=HELD):
        """A COD order as placed before this rule: a TTL hold, long lapsed."""
        order = self._cod_order()
        order.stock_reservations.update(
            id=models.F("id") + 1000,
            status=hold,
            expires_at=timezone.now() - timedelta(days=2),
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
                out = StringIO()
                with self.assertNoLogs("orders.inventory", level="ERROR"):
                    call_command("expire_reservations", stdout=out)
                    sweep()
                self.assertIn(
                    "expire_reservations: restored 1 COD hold(s).\n", out.getvalue()
                )
                self.assertEqual(self._holds(order), [HELD])
                with later(minutes=60 * 24 * 365):
                    self.assertEqual(self._available(), 0)

    def test_the_sweep_restores_a_hold_on_a_product_without_variants(self):
        order = self._old_order()
        order.stock_reservations.update(variant=None)
        order.items.update(variant=None)
        ProductVariant.objects.filter(pk=self.variant.pk).delete()
        sweep()
        self.assertEqual(self._holds(order), [HELD])

    def test_the_sweep_does_not_revive_an_ended_hold(self):
        order = self._cod_order()
        for state in (RELEASED, CONVERTED):
            with self.subTest(state=state):
                order.stock_reservations.update(
                    status=state, expires_at=timezone.now() - timedelta(days=2)
                )
                sweep()
                self.assertEqual(self._holds(order), [state])

    def test_the_sweep_leaves_ended_cod_orders_alone(self):
        order = self._old_order(hold=EXPIRED)
        for changes in (
            {"status": "cancelled"},
            {"status": "delivered"},
            {"payment_status": "cod_collected"},
            {"payment_status": "cod_refused"},
            {"payment_method": "prepaid", "payment_status": "pending"},
            {"payment_method": "prepaid"},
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

    def test_the_sweep_does_not_rehold_orders_already_handed_over(self):
        # Delivered by hand before the rule, with stock corrected by adjustment.
        self.variant.stock = 3
        self.variant.save(update_fields=["stock"])
        staff = self.make_staff()
        for _ in range(2):
            order = self._old_order()
            order.stock_reservations.update(id=models.F("id") + order.pk)
            for status in ("confirmed", "shipped", "delivered"):
                order.status = status
                order.save(update_fields=["status"])
            self.product.adjust_stock(
                staff,
                -1,
                StockMovement.Reason.CORRECTION,
                "handed over",
                variant=self.variant,
            )
        with self.assertNoLogs("orders.inventory", level="ERROR"):
            sweep()
        self.assertEqual((self._stock(), self._available()), (1, 1))
        response = self._place(self._buyer_with_cart(), "prepaid")
        self.assertEqual(response.status_code, 201, response.data)

    def test_a_qc_refusal_of_units_already_sold_takes_nothing_more(self):
        self.variant.stock = 3
        self.variant.save(update_fields=["stock"])
        order = self._cod_order()
        self.product.adjust_stock(
            None,
            -1,
            StockMovement.Reason.SALE,
            "sold",
            variant=self.variant,
            order=order,
        )
        self._scan(self._parcel(order), "exception", "rto")
        self.assertEqual(self._stock(), 2)
        self.assertEqual(self._holds(order), [CONVERTED])
        self.assertFalse(
            StockMovement.objects.filter(
                order=order, reason=StockMovement.Reason.CORRECTION
            ).exists()
        )

    def test_restoring_an_oversold_hold_reports_the_later_order(self):
        first = self._old_order()
        second = self._old_order()
        # Stock on another variant must not hide the shortfall on this one.
        self.make_variant(product=self.product, name="Other", stock=5)
        out = StringIO()
        with self.assertLogs("orders.inventory", level="ERROR") as logs:
            call_command("expire_reservations", stdout=out)
        self.assertIn("restored 2 COD hold(s).", out.getvalue())
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [
                f"COD order {second.pk} has no stock left for product "
                f"{self.product.pk} variant {self.variant.pk}: short by 1 "
                "(operator review)"
            ],
        )
        with self.assertNoLogs("orders.inventory", level="ERROR"):
            sweep()
        self.assertEqual(self._holds(first) + self._holds(second), [HELD, HELD])


@tag("orders")
@ApiSettings
@override_settings(COD_ENABLED=True)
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
        self.variant.stock = 2
        self.variant.save(update_fields=["stock"])
        order = self._cod_order()
        untouched = self._cod_order()
        StockReservation.objects.update(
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
        self.assertEqual(self._holds(untouched), [HELD])

    def test_the_restore_survives_a_product_deleted_under_it(self):
        order = self._cod_order()
        order.items.update(variant=None)
        order.stock_reservations.update(variant=None)
        ProductVariant.objects.all().delete()
        order.stock_reservations.update(
            status=EXPIRED, expires_at=timezone.now() - timedelta(days=2)
        )
        with transaction.atomic():
            Product.objects.get(pk=self.product.pk).delete()
            threads, errors = self._run(sweep)
            self._await_lock_waiter()
        threads[0].join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(self._holds(order), [])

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
        self.fail("the sweep never waited for a lock")
