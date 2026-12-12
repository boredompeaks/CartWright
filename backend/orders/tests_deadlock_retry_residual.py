"""#115 residual: deadlock retry around checkout creation and refund settle.

The retry is the shared ``orders.inventory.with_deadlock_retries`` (bounded,
PG 40P01/40001 only, ERROR-logged on exhaustion). These pins prove the two
new call sites: the checkout atomic block and the refund settlement wrap —
the latter placed after the gateway call, so a settle retry cannot re-call
the gateway or double-settle.
"""

from decimal import Decimal
from unittest import mock

from django.db import OperationalError
from django.test import tag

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

    def test_settle_deadlock_once_settles_exactly_once_gateway_called_once(self):
        order = self.captured_order()
        real_settle = refund_module._settle_refund
        attempts = []

        def flaky_settle(**kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise OperationalError("deadlock detected (40P01)")
            return real_settle(**kwargs)

        gateway_calls = []
        receipt = self._issue_with_flaky_settle(order, flaky_settle, gateway_calls)

        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(gateway_calls), 1)
        self.assertFalse(receipt.replayed)
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_SETTLE1")
        self.assertEqual(Refund.refunded_total(order), Decimal("300.00"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")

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
