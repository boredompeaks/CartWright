"""#115 residual: deadlock retry around checkout creation and refund settle.

The retry is the shared ``orders.inventory.with_deadlock_retries`` (bounded,
PG 40P01/40001 only, ERROR-logged on exhaustion). These pins prove the two
new call sites: the checkout atomic block and the refund settlement wrap —
the latter placed after the gateway call, so a settle retry cannot re-call
the gateway or double-settle. The settle pin is a real PG deadlock
(TransactionTestCase, PG-only skip) so the wrap's outside-atomic placement
is itself proved, not just its counting.
"""

import logging
import threading
import time
import unittest
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.db import OperationalError, connection, transaction
from django.test import RequestFactory, TransactionTestCase, tag
from django.utils import timezone

from cart.models import CartItem
from orders import refunds as refund_module
from orders.models import Order, Refund
from orders.refunds import issue_refund
from orders.tests import OrderTestBase
from orders.tests_refunds import RefundTestBase
from orders.views import checkout as checkout_module
from products.models import StockReservation


@tag("orders")
class CheckoutDeadlockRetryTests(OrderTestBase):
    def test_deadlock_once_inside_atomic_creates_exactly_one_order_and_holds(self):
        real_mint = checkout_module._mint_order_reservations
        attempts = []

        def flaky_mint(order, lines, user):
            attempts.append(order.pk)
            if len(attempts) == 1:
                raise OperationalError("deadlock detected (40P01)")
            return real_mint(order, lines, user)

        with mock.patch.object(
            checkout_module, "_mint_order_reservations", side_effect=flaky_mint
        ):
            res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(attempts), 2)
        order = Order.objects.get(user=self.buyer)
        self.assertEqual(Order.objects.filter(user=self.buyer).count(), 1)
        self.assertEqual(order.id, res.data["id"])
        self.assertEqual(order.items.count(), 1)
        self.assertEqual(
            StockReservation.objects.filter(order=order, status="active").count(), 1
        )

    def test_retry_after_cart_cleared_refuses_instead_of_ordering_stale_lines(self):
        # Devin review on PR181: the retry must re-resolve the cart, not
        # reuse lines evaluated before the deadlocked attempt. A concurrent
        # capture empties the linked cart when it commits; the retry then
        # answers the empty-cart refusal instead of minting a second order
        # from the stale snapshot.
        real_mint = checkout_module._mint_order_reservations
        real_resolve = checkout_module._resolve_checkout_cart
        mint_calls = []
        resolve_calls = []

        def flaky_mint(order, lines, user):
            mint_calls.append(order.pk)
            if len(mint_calls) == 1:
                raise OperationalError("deadlock detected (40P01)")
            return real_mint(order, lines, user)

        def clearing_resolve(request):
            resolve_calls.append(1)
            if len(resolve_calls) == 2:
                CartItem.objects.filter(cart__user=self.buyer).delete()
            return real_resolve(request)

        with (
            mock.patch.object(
                checkout_module, "_mint_order_reservations", side_effect=flaky_mint
            ),
            mock.patch.object(
                checkout_module, "_resolve_checkout_cart", side_effect=clearing_resolve
            ),
        ):
            res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Cart is empty")
        self.assertEqual(len(mint_calls), 1)
        self.assertEqual(Order.objects.filter(user=self.buyer).count(), 0)
        self.assertEqual(StockReservation.objects.filter(owner=self.buyer).count(), 0)

    def test_non_deadlock_error_is_not_retried_and_writes_nothing(self):
        calls = []

        def fail_mint(order, lines, user):
            calls.append(order.pk)
            raise OperationalError("connection refused")

        with mock.patch.object(
            checkout_module, "_mint_order_reservations", side_effect=fail_mint
        ):
            with self.assertRaises(OperationalError):
                self.checkout()
        self.assertEqual(len(calls), 1)
        self.assertEqual(Order.objects.filter(user=self.buyer).count(), 0)
        self.assertEqual(StockReservation.objects.filter(owner=self.buyer).count(), 0)

    def test_deadlock_exhaustion_surfaces_with_no_partial_writes(self):
        calls = []

        def always_deadlocked(order, lines, user):
            calls.append(order.pk)
            raise OperationalError("deadlock detected (40P01)")

        with mock.patch.object(
            checkout_module, "_mint_order_reservations", side_effect=always_deadlocked
        ):
            with self.assertLogs("orders.inventory", level="ERROR") as logs:
                with self.assertRaises(OperationalError):
                    self.checkout()
        self.assertEqual(len(calls), 3)
        self.assertTrue(any("exhausted" in line for line in logs.output))
        self.assertEqual(Order.objects.filter(user=self.buyer).count(), 0)
        self.assertEqual(StockReservation.objects.filter(owner=self.buyer).count(), 0)


@tag("orders")
class RefundSettleDeadlockRetryTests(RefundTestBase):
    def _issue_with_flaky_settle(self, order, flaky_settle, gateway_calls):
        def fake_gateway(*, payment_id, amount, idempotency_key, currency=None):
            gateway_calls.append(payment_id)
            return "rfnd_SETTLE1"

        with (
            mock.patch.object(
                refund_module, "refund_payment", side_effect=fake_gateway
            ),
            mock.patch.object(
                refund_module, "_settle_refund", side_effect=flaky_settle
            ),
        ):
            return issue_refund(
                self.request_by(self.finance),
                order_id=order.pk,
                amount=Decimal("300.00"),
                reason="Damaged in transit",
                source="test",
                idempotency_key="refund-settle-deadlock-test",
            )

    def test_settle_non_deadlock_error_is_not_retried(self):
        order = self.captured_order()
        attempts = []

        def fail_settle(**kwargs):
            attempts.append(1)
            raise OperationalError("connection refused")

        gateway_calls = []
        with self.assertRaises(OperationalError):
            self._issue_with_flaky_settle(order, fail_settle, gateway_calls)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(gateway_calls), 1)
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.status, Refund.Status.PENDING)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")

    def test_settle_deadlock_exhaustion_surfaces_gateway_called_once(self):
        order = self.captured_order()
        attempts = []

        def always_deadlocked(**kwargs):
            attempts.append(1)
            raise OperationalError("deadlock detected (40P01)")

        gateway_calls = []
        with self.assertLogs("orders.inventory", level="ERROR") as logs:
            with self.assertRaises(OperationalError):
                self._issue_with_flaky_settle(order, always_deadlocked, gateway_calls)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(gateway_calls), 1)
        self.assertTrue(any("exhausted" in line for line in logs.output))
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.status, Refund.Status.PENDING)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(Refund.refunded_total(order), Decimal("0.00"))


@tag("orders")
@unittest.skipUnless(
    connection.vendor == "postgresql", "real PG deadlock (40P01) proof"
)
class RealSettleDeadlockRetryTests(TransactionTestCase):
    """Real two-transaction deadlock inside the settle atomic (#183 C2).

    The mocked-OperationalError pin this replaces could not see placement:
    it passed even with the retry wrap inside ``_settle_refund``'s atomic,
    where a real 40P01 aborts the whole transaction and no in-transaction
    retry can recover. Here a genuine PG lock cycle aborts the first
    settle attempt; only the outside-atomic wrap can retry it to success.
    Lock order: settle takes Order -> Refund (its UPDATE); the adversary
    takes Refund -> Order. A "pauser" connection queues an ACCESS
    EXCLUSIVE refunds-table lock behind the adversary's share lock,
    parking the settle txn at its first refunds SELECT just after it
    locks the order row. Cancelling the pauser releases settle toward
    its Refund UPDATE; the adversary queues on the order row only after
    pg_locks shows settle waiting on the adversary's xid, so settle is
    the longest waiter when PG's detector fires and the settle txn is
    aborted — asserted via the adversary taking the order lock only
    after that rollback. Only the outside-atomic wrap can retry it.
    """

    def setUp(self):
        self.buyer = User.objects.create_user(
            "deadlock-buyer", "deadlock-buyer@example.com", "S3cure-Passphrase!"
        )
        self.finance = User.objects.create_user(
            "deadlock-finance",
            "deadlock-finance@example.com",
            "S3cure-Passphrase!",
            is_staff=True,
        )
        self.order = Order.objects.create(
            user=self.buyer,
            full_name="Deadlock Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="captured",
            total_amount=Decimal("900.00"),
            paid_at=timezone.now(),
            razorpay_order_id="order_DEADLOCK1",
            razorpay_payment_id="pay_DEADLOCK1",
        )

    def test_real_pg_deadlock_in_settle_retried_once_outside_atomic(self):
        order_pk = self.order.pk
        refund_locked = threading.Event()
        pauser_pid_ready = threading.Event()
        gateway_calls = []
        adversary_state = {}
        pauser_state = {}
        settle_state = {}

        def adversary(refund_pk):
            try:
                with transaction.atomic():
                    Refund.objects.select_for_update().get(pk=refund_pk)
                    refund_locked.set()
                    # Queue on the order row only after the settle txn is
                    # observed waiting on this txn's xid (its UPDATE on the
                    # refund row): settle is then the longest waiter in the
                    # cycle, so its backend is the one whose deadlock check
                    # fires and PG aborts the settle txn, not this one.
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        settle_pid = settle_state.get("pid")
                        if settle_pid is None:
                            continue
                        with connection.cursor() as cursor:
                            cursor.execute(
                                "SELECT COUNT(*) FROM pg_locks "
                                "WHERE pid = %s AND locktype = 'transactionid' "
                                "AND NOT granted",
                                [settle_pid],
                            )
                            if cursor.fetchone()[0]:
                                adversary_state["saw_settle_wait"] = True
                                break
                        time.sleep(0.001)
                    Order.objects.select_for_update().get(pk=order_pk)
                    adversary_state["order_lock"] = "acquired"
                # Committing here releases both locks for the retry.
            except Exception as exc:  # surfaced by assertions below
                adversary_state["error"] = repr(exc)
            finally:
                connection.close()

        def pauser():
            # Queues an ACCESS EXCLUSIVE lock on the refunds table behind
            # the adversary's granted share lock; PG's fair lock queue then
            # parks the settle txn at its first refunds SELECT, just after
            # it locks the order row. Main cancels this backend to release
            # the settle txn toward its Refund UPDATE.
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pauser_state["pid"] = cursor.fetchone()[0]
                    cursor.execute("SET lock_timeout = '60s'")
                pauser_pid_ready.set()
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute(
                            f"LOCK TABLE {Refund._meta.db_table} "
                            "IN ACCESS EXCLUSIVE MODE"
                        )
                    pauser_state["lock"] = "acquired"
            except Exception as exc:  # surfaced by assertions below
                pauser_state["error"] = repr(exc)
            finally:
                connection.close()

        def fake_gateway(*, payment_id, amount, idempotency_key, currency=None):
            gateway_calls.append(payment_id)
            refund_pk = Refund.objects.get(order_id=order_pk).pk
            adversary_state["thread"] = threading.Thread(
                target=adversary, args=(refund_pk,)
            )
            adversary_state["refund_pk"] = refund_pk
            adversary_state["thread"].start()
            if not refund_locked.wait(timeout=10):
                raise RuntimeError("adversary never locked the refund row")
            pauser_state["thread"] = threading.Thread(target=pauser)
            pauser_state["thread"].start()
            if not pauser_pid_ready.wait(timeout=10):
                raise RuntimeError("pauser never reported its backend pid")
            return "rfnd_REALDEADLOCK1"

        def settle_worker():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    settle_state["pid"] = cursor.fetchone()[0]
                request = RequestFactory().post("/")
                request.user = self.finance
                settle_state["receipt"] = issue_refund(
                    request,
                    order_id=order_pk,
                    amount=Decimal("300.00"),
                    reason="Damaged in transit",
                    source="test",
                    idempotency_key="refund-real-deadlock-test",
                )
            except Exception as exc:  # surfaced by assertions below
                settle_state["error"] = repr(exc)
            finally:
                connection.close()

        worker = threading.Thread(target=settle_worker)
        log_messages = []

        class _Capture(logging.Handler):
            def emit(self, record):
                log_messages.append(record.getMessage())

        inventory_logger = logging.getLogger("orders.inventory")
        capture = _Capture(level=logging.INFO)
        previous_level = inventory_logger.level
        inventory_logger.setLevel(logging.INFO)
        inventory_logger.addHandler(capture)
        try:
            with mock.patch.object(
                refund_module, "refund_payment", side_effect=fake_gateway
            ):
                worker.start()
                # Confirm the pauser's ACCESS EXCLUSIVE request is queued
                # in pg_locks, then cancel it to release the parked settle.
                pauser_pid = None
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and pauser_pid is None:
                    pauser_pid = pauser_state.get("pid")
                    if pauser_pid is None:
                        time.sleep(0.001)
                if pauser_pid is not None:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        with connection.cursor() as cursor:
                            cursor.execute(
                                "SELECT COUNT(*) FROM pg_locks "
                                "WHERE pid = %s AND locktype = 'relation' "
                                "AND mode = 'AccessExclusiveLock' AND NOT granted",
                                [pauser_pid],
                            )
                            if cursor.fetchone()[0]:
                                break
                        time.sleep(0.001)
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_cancel_backend(%s)", [pauser_pid])
                        pauser_state["cancelled"] = cursor.fetchone()[0]
                worker.join(timeout=30)
        finally:
            inventory_logger.removeHandler(capture)
            inventory_logger.setLevel(previous_level)
        adversary_thread = adversary_state.get("thread")
        if adversary_thread is not None:
            adversary_thread.join(timeout=30)
        pauser_thread = pauser_state.get("thread")
        if pauser_thread is not None:
            pauser_thread.join(timeout=30)

        self.assertFalse(worker.is_alive(), "settle thread hung")
        self.assertNotIn("error", settle_state, settle_state)
        self.assertIsNotNone(adversary_thread, "adversary never started")
        self.assertFalse(adversary_thread.is_alive(), "adversary thread hung")
        self.assertIsNotNone(pauser_thread, "pauser never started")
        self.assertFalse(pauser_thread.is_alive(), "pauser thread hung")
        self.assertTrue(pauser_state.get("cancelled"), pauser_state)
        self.assertIn("canceling statement", pauser_state.get("error", ""))
        self.assertTrue(adversary_state.get("saw_settle_wait"), adversary_state)
        self.assertNotIn("error", adversary_state, adversary_state)
        # The settle txn was the deadlock victim: the adversary could only
        # take the order lock once the aborted settle rolled back.
        self.assertEqual(adversary_state.get("order_lock"), "acquired")
        self.assertTrue(
            any("deadlocked (attempt 1/3)" in line for line in log_messages),
            log_messages,
        )
        self.assertEqual(gateway_calls, ["pay_DEADLOCK1"])
        receipt = settle_state["receipt"]
        self.assertFalse(receipt.replayed)
        self.assertEqual(receipt.refund.pk, adversary_state["refund_pk"])
        self.assertEqual(Refund.objects.filter(order_id=order_pk).count(), 1)
        refund = Refund.objects.get(order_id=order_pk)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.amount, Decimal("300.00"))
        self.assertEqual(refund.gateway_refund_id, "rfnd_REALDEADLOCK1")
        self.assertEqual(Refund.refunded_total(self.order), Decimal("300.00"))
        self.order.refresh_from_db()
        self.assertEqual(self.order.payment_status, "partially_refunded")
