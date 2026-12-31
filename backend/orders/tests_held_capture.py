"""Slice C (#86): verify-held capture binds the gateway money.

Invariants I-C1..I-C7. Hand-written literals throughout: the fixture order
totals 1200.50 INR (120050 minor units) unless a test says otherwise.
"""

import hashlib
import hmac
import json
import threading
from decimal import Decimal
from unittest import mock

import razorpay
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test import (
    RequestFactory,
    SimpleTestCase,
    TransactionTestCase,
    override_settings,
    tag,
)
from django.utils import timezone
from rest_framework.test import APIClient

from common.models import AuditEvent
from orders.inventory import CouponUsageExceeded
from orders.models import Order, PaymentEvent, Refund
from orders.tests_webhooks import WEBHOOK_SECRET, WebhookTestCase
from orders.views import payment as payment_views
from products.models import Product, StockMovement, StockReservation


def _assert_held_shape(test, order, *, payment_id="pay_TEST9", minor=120050):
    order.refresh_from_db()
    test.assertEqual(order.status, "pending")
    test.assertEqual(order.fulfilment_status, "unfulfilled")
    test.assertEqual(order.payment_status, "captured")
    test.assertEqual(order.razorpay_payment_id, payment_id)
    test.assertIsNotNone(order.paid_at)
    test.assertEqual(order.razorpay_order_minor_units, minor)


@tag("orders")
class InventoryHelperPinTests(SimpleTestCase):
    def test_coupon_capture_eligible_none_coupon_is_eligible(self):
        # No coupon attached: nothing to be ineligible about.
        from orders.inventory import coupon_capture_eligible

        self.assertTrue(coupon_capture_eligible(None, object()))

    def test_coupon_capture_eligible_window_boundaries_are_inclusive(self):
        # The validity window is inclusive at both ends (<= now <=).
        from datetime import timedelta
        from types import SimpleNamespace

        from orders.inventory import coupon_capture_eligible

        now = timezone.now()
        coupon = SimpleNamespace(
            active=True,
            valid_from=now - timedelta(hours=1),
            valid_until=now + timedelta(hours=1),
            usage_limit=None,
        )
        self.assertTrue(coupon_capture_eligible(coupon, object(), now=now))
        coupon.valid_from = now
        self.assertTrue(coupon_capture_eligible(coupon, object(), now=now))
        coupon.valid_from = now - timedelta(hours=1)
        coupon.valid_until = now
        self.assertTrue(coupon_capture_eligible(coupon, object(), now=now))
        coupon.valid_until = now - timedelta(minutes=1)
        self.assertFalse(coupon_capture_eligible(coupon, object(), now=now))
        coupon.valid_until = now + timedelta(hours=1)
        coupon.valid_from = now + timedelta(minutes=1)
        self.assertFalse(coupon_capture_eligible(coupon, object(), now=now))


@tag("orders")
class InventoryCouponHoldPinTests(WebhookTestCase):
    def test_cancelled_orders_do_not_count_as_coupon_holds(self):
        from orders.inventory import valid_coupon_hold_count

        coupon = self.make_coupon(code="HOLDX1", usage_limit=5)
        live = self.make_pending_order(username="hold-live")
        self.attach_coupon(live, coupon)
        cancelled = self.make_pending_order(
            gateway_order="order_CANCEL9", username="hold-cancelled"
        )
        self.attach_coupon(cancelled, coupon)
        cancelled.status = "cancelled"
        cancelled.save(update_fields=["status"])

        self.assertEqual(valid_coupon_hold_count(coupon), 1)

    def test_equal_timestamp_holds_rank_by_pk(self):
        from orders.inventory import coupon_capture_available

        coupon = self.make_coupon(code="HOLDTIE9", usage_limit=1)
        first = self.make_pending_order(username="hold-first")
        self.attach_coupon(first, coupon)
        second = self.make_pending_order(
            gateway_order="order_TIE9", username="hold-second"
        )
        self.attach_coupon(second, coupon)
        stamp = timezone.now()
        Order.objects.filter(pk__in=[first.pk, second.pk]).update(created_at=stamp)
        first.refresh_from_db()
        second.refresh_from_db()

        self.assertTrue(coupon_capture_available(coupon, first))
        self.assertFalse(coupon_capture_available(coupon, second))

    def test_missing_product_reports_zero_available(self):
        from types import SimpleNamespace

        from orders.inventory import StockUnavailable, lock_available_products

        line = SimpleNamespace(product_id=999999, quantity=2)
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products([line])
        self.assertEqual(caught.exception.product_id, 999999)
        self.assertEqual(caught.exception.requested, 2)
        self.assertEqual(caught.exception.available, 0)


@tag("orders")
class VerifyHeldBindTests(WebhookTestCase):
    def _login_and_mock(self, order):
        self.api_login()
        return self.razorpay_mock(order_id=order.razorpay_order_id)

    def test_ic1_verify_stock_precheck_refusal_binds_held_for_refund(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        hold = self.hold_for(order, product, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        self._login_and_mock(order)

        res = self._verify(order)

        # Response semantics unchanged by the bind: the same wire 409.
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(
            res.data["error"],
            "An item is no longer available in the requested quantity",
        )
        _assert_held_shape(self, order)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        product.refresh_from_db()
        self.assertEqual(product.stock, 1)
        self.assertEqual(StockMovement.objects.count(), 0)
        audit = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_STOCK_CONFLICT
        )
        self.assertEqual(audit.order, order)
        self.assertEqual(audit.detail["settlement"], "held_for_refund")
        self.assertEqual(audit.detail["product_id"], product.id)
        self.assertEqual(audit.detail["requested"], 4)
        self.assertEqual(audit.detail["available"], 1)

    def test_ic1_commit_stock_refusal_binds_held_for_refund(self):
        # Twin lines (2 + 2) pass the per-line pre-check against stock 3 but
        # the sale writer's summed demand (4) refuses.
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)
        self.add_item(order, product=product, quantity=2)
        hold = self.hold_for(order, product, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=3)
        product.variants.update(stock=3)
        self._login_and_mock(order)

        res = self._verify(order)

        self.assertEqual(res.status_code, 409, res.data)
        _assert_held_shape(self, order)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 3)
        self.assertEqual(StockMovement.objects.count(), 0)
        audit = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_STOCK_CONFLICT
        )
        self.assertEqual(audit.detail["settlement"], "held_for_refund")
        self.assertEqual(audit.detail["requested"], 4)
        self.assertEqual(audit.detail["available"], 3)

    def test_ic2_verify_coupon_precheck_refusal_binds_held_for_refund(self):
        order = self.make_pending_order()
        coupon = self.make_coupon(code="HELDCPN", usage_limit=1, used_count=1)
        product = self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)
        hold = self.hold_for(order, product, quantity=1)
        self._login_and_mock(order)

        res = self._verify(order)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["error"], "The coupon is no longer valid")
        _assert_held_shape(self, order)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        product.refresh_from_db()
        self.assertEqual(product.stock, 10)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(StockMovement.objects.count(), 0)
        audit = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_COUPON_INVALID
        )
        self.assertEqual(audit.order, order)
        self.assertEqual(audit.detail["settlement"], "held_for_refund")
        self.assertEqual(audit.detail["coupon_id"], coupon.pk)

    def test_ic2_commit_coupon_refusal_binds_held_for_refund(self):
        order = self.make_pending_order()
        coupon = self.make_coupon(code="HELDCPN2", usage_limit=1)
        product = self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)
        hold = self.hold_for(order, product, quantity=1)
        self._login_and_mock(order)

        with mock.patch.object(
            payment_views,
            "commit_order_sale",
            side_effect=CouponUsageExceeded(coupon.pk, 1, 1),
        ):
            res = self._verify(order)

        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["error"], "The coupon is no longer valid")
        _assert_held_shape(self, order)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)
        self.assertEqual(StockMovement.objects.count(), 0)
        audit = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_COUPON_INVALID
        )
        self.assertEqual(audit.detail["settlement"], "held_for_refund")
        self.assertEqual(audit.detail["coupon_id"], coupon.pk)

    def test_ic1_helper_binds_row_shape_and_preserves_existing_paid_at(self):
        from orders.inventory import bind_held_capture

        order = self.make_pending_order()
        product = self.add_item(order, quantity=1)
        hold = self.hold_for(order, product, quantity=1)
        stamp = timezone.now()
        Order.objects.filter(pk=order.pk).update(paid_at=stamp)

        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            bind_held_capture(
                locked,
                gateway_payment_id="pay_DIRECT1",
                amount_minor=120050,
                source="verify_stock",
            )

        order.refresh_from_db()
        self.assertEqual(order.paid_at, stamp)
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_DIRECT1")
        self.assertEqual(order.razorpay_order_minor_units, 120050)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)

    def test_ic1_helper_reconciles_a_recorded_early_refund(self):
        from orders.inventory import bind_held_capture

        order = self.make_pending_order(gateway_payment=None)
        PaymentEvent.objects.create(
            event_id="evt_EARLY_HELD",
            dedup_key="early-held-dedup-key",
            event_type="payment.refunded",
            payload={
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_EARLY_HELD",
                            "payment_id": "pay_HELD1",
                            "amount": 20000,
                            "currency": "INR",
                            "status": "processed",
                        }
                    }
                },
            },
            gateway_payment_id="pay_HELD1",
            amount=Decimal("200.00"),
            outcome=PaymentEvent.Outcome.RECORDED,
        )

        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            bind_held_capture(
                locked,
                gateway_payment_id="pay_HELD1",
                amount_minor=120050,
                source="verify_stock",
            )

        refund = Refund.objects.get()
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.gateway_refund_id, "rfnd_EARLY_HELD")
        self.assertEqual(refund.amount, Decimal("200.00"))
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("1000.50"))

    def _make_stock_held(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        self.hold_for(order, product, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        client_mock = self._login_and_mock(order)
        res = self._verify(order)
        self.assertEqual(res.status_code, 409, res.data)
        return order, product, client_mock

    def test_ic3_held_order_is_refund_admissible_end_to_end(self):
        from orders.refunds import issue_refund

        order, _product, client_mock = self._make_stock_held()
        client_mock.refund.create.return_value = {
            "id": "rfnd_HELDC1",
            "status": "processed",
        }
        staff = self.make_user("held-refund-staff")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        request = RequestFactory().post("/")
        request.user = staff

        refund_key = "ic3" + "ref"
        receipt = issue_refund(
            request,
            order_id=order.pk,
            reason="held capture refund",
            idempotency_key=refund_key,
        )

        self.assertEqual(receipt.refund.status, Refund.Status.PROCESSED)
        self.assertEqual(receipt.refund.amount, Decimal("1200.50"))
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_HELDC1")
        _call_args = client_mock.refund.create.call_args
        self.assertEqual(
            _call_args.args[0],
            {
                "payment_id": "pay_TEST9",
                "amount": 120050,
                "notes": {
                    "refund_attempt": f"refund-{receipt.refund.pk}-order-{order.pk}"
                },
            },
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))

    def test_ic4_reverify_after_bind_writes_no_second_sale(self):
        order, product, _mock = self._make_stock_held()

        res = self._verify(order)

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "This order has already been processed")
        _assert_held_shape(self, order)
        product.refresh_from_db()
        self.assertEqual(product.stock, 1)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_ic4_webhook_after_bind_writes_no_second_sale(self):
        order, product, _mock = self._make_stock_held()

        response = self.deliver(self.capture_event(order), event_id="evt_IC4")

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get(event_id="evt_IC4")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        _assert_held_shape(self, order)
        product.refresh_from_db()
        self.assertEqual(product.stock, 1)
        self.assertEqual(StockMovement.objects.count(), 0)


@tag("orders")
class CouponEligibilityWriterTests(WebhookTestCase):
    """C5 (#86 coupon-truth slice): the sale writer refuses exactly the
    coupons initiation/verify refuse (active + window + slot), evaluated
    on the freshly locked coupon row, so an expired/inactive coupon
    cannot capture through the signed webhook path. Dispositions are
    unchanged: webhook held-bind REFUSED, verify 409 held."""

    def _setup(self, *, code, username, gateway_order, **coupon_kwargs):
        from datetime import timedelta

        now = timezone.now()
        coupon_kwargs.setdefault("valid_from", now - timedelta(days=1))
        coupon_kwargs.setdefault("valid_until", now + timedelta(days=1))
        coupon_kwargs.setdefault("usage_limit", 5)
        order = self.make_pending_order(username=username, gateway_order=gateway_order)
        product = self.add_item(order, quantity=1)
        coupon = self.make_coupon(code=code, **coupon_kwargs)
        self.attach_coupon(order, coupon)
        hold = self.hold_for(order, product, quantity=1)
        return order, product, coupon, hold

    def _assert_webhook_held(self, order, product, coupon, hold, event_id):
        _assert_held_shape(self, order)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        product.refresh_from_db()
        self.assertEqual(product.stock, 10)
        self.assertEqual(product.variants.get().stock, 10)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)
        self.assertEqual(StockMovement.objects.count(), 0)
        event = PaymentEvent.objects.get(event_id=event_id)
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        audit = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_COUPON_INVALID
        )
        self.assertEqual(audit.order, order)
        self.assertEqual(audit.detail["settlement"], "held_for_refund")
        self.assertEqual(audit.detail["coupon_id"], coupon.pk)
        self.assertEqual(audit.detail["used_count"], 0)
        self.assertEqual(audit.detail["usage_limit"], 5)

    def _deliver(self, order, event_id, frozen=None):
        if frozen is None:
            return self.deliver(self.capture_event(order), event_id=event_id)
        with mock.patch.object(timezone, "now", return_value=frozen):
            return self.deliver(self.capture_event(order), event_id=event_id)

    def _assert_webhook_sold(self, order, product, coupon, hold, event_id):
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(order.razorpay_order_minor_units, 120050)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.CONVERTED)
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 9)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(StockMovement.objects.count(), 1)
        movement = StockMovement.objects.get()
        self.assertEqual(movement.delta, -1)
        self.assertEqual(movement.stock_after, 9)
        event = PaymentEvent.objects.get(event_id=event_id)
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)

    def test_expired_coupon_webhook_capture_is_refused_held_not_sold(self):
        from datetime import timedelta

        order, product, coupon, hold = self._setup(
            code="C5EXPIRED",
            username="c5-expired",
            gateway_order="order_C5EXP",
            valid_until=timezone.now() - timedelta(minutes=1),
        )
        response = self._deliver(order, "evt_C5EXPIRED")
        self.assertEqual(response.status_code, 200)
        self._assert_webhook_held(order, product, coupon, hold, "evt_C5EXPIRED")

    def test_inactive_coupon_webhook_capture_is_refused_held_not_sold(self):
        order, product, coupon, hold = self._setup(
            code="C5INACTIVE",
            username="c5-inactive",
            gateway_order="order_C5INACT",
            active=False,
        )
        response = self._deliver(order, "evt_C5INACTIVE")
        self.assertEqual(response.status_code, 200)
        self._assert_webhook_held(order, product, coupon, hold, "evt_C5INACTIVE")

    def test_not_yet_valid_coupon_webhook_capture_is_refused_held_not_sold(self):
        from datetime import timedelta

        order, product, coupon, hold = self._setup(
            code="C5NOTYET",
            username="c5-notyet",
            gateway_order="order_C5NOTYET",
            valid_from=timezone.now() + timedelta(minutes=1),
            valid_until=timezone.now() + timedelta(days=1),
        )
        response = self._deliver(order, "evt_C5NOTYET")
        self.assertEqual(response.status_code, 200)
        self._assert_webhook_held(order, product, coupon, hold, "evt_C5NOTYET")

    def test_active_in_window_coupon_with_slot_webhook_capture_commits(self):
        order, product, coupon, hold = self._setup(
            code="C5ACTIVE",
            username="c5-active",
            gateway_order="order_C5ACTIVE",
        )
        response = self._deliver(order, "evt_C5ACTIVE")
        self.assertEqual(response.status_code, 200)
        self._assert_webhook_sold(order, product, coupon, hold, "evt_C5ACTIVE")

    def test_coupon_at_valid_until_boundary_commits_literal_equality(self):
        # Existing eligible semantics are inclusive: valid_from <= now
        # <= valid_until. At frozen now == valid_until the writer (under
        # the coupon row lock, on the fresh row) must still sell.
        from datetime import timedelta

        frozen = timezone.now()
        order, product, coupon, hold = self._setup(
            code="C5ATEND",
            username="c5-at-end",
            gateway_order="order_C5ATEND",
            valid_from=frozen - timedelta(days=1),
            valid_until=frozen,
        )
        response = self._deliver(order, "evt_C5ATEND", frozen=frozen)
        self.assertEqual(response.status_code, 200)
        self._assert_webhook_sold(order, product, coupon, hold, "evt_C5ATEND")

    def test_coupon_at_valid_from_boundary_commits_literal_equality(self):
        from datetime import timedelta

        frozen = timezone.now()
        order, product, coupon, hold = self._setup(
            code="C5ATSTART",
            username="c5-at-start",
            gateway_order="order_C5ATSTART",
            valid_from=frozen,
            valid_until=frozen + timedelta(days=1),
        )
        response = self._deliver(order, "evt_C5ATSTART", frozen=frozen)
        self.assertEqual(response.status_code, 200)
        self._assert_webhook_sold(order, product, coupon, hold, "evt_C5ATSTART")

    def test_coupon_one_microsecond_past_valid_until_is_refused_held(self):
        from datetime import timedelta

        frozen = timezone.now()
        order, product, coupon, hold = self._setup(
            code="C5PASTEND",
            username="c5-past-end",
            gateway_order="order_C5PASTEND",
            valid_from=frozen - timedelta(days=1),
            valid_until=frozen - timedelta(microseconds=1),
        )
        response = self._deliver(order, "evt_C5PASTEND", frozen=frozen)
        self.assertEqual(response.status_code, 200)
        self._assert_webhook_held(order, product, coupon, hold, "evt_C5PASTEND")

    def test_expired_coupon_verify_is_409_held_unchanged(self):
        from datetime import timedelta

        order, product, coupon, hold = self._setup(
            code="C5VEXPIRED",
            username="c5-v-expired",
            gateway_order="order_C5VEXP",
            valid_until=timezone.now() - timedelta(minutes=1),
        )
        self.api_login("c5-v-expired")
        self.razorpay_mock(order_id=order.razorpay_order_id)
        res = self._verify(order)
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data["error"], "The coupon is no longer valid")
        _assert_held_shape(self, order)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 10)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)
        self.assertEqual(StockMovement.objects.count(), 0)
        audit = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_COUPON_INVALID
        )
        self.assertEqual(audit.detail["settlement"], "held_for_refund")
        self.assertEqual(audit.detail["coupon_id"], coupon.pk)


def _refund_body(
    payment_id="pay_TEST9", refund_id="rfnd_EARLY", amount=20000, currency=None
):
    entity = {
        "id": refund_id,
        "payment_id": payment_id,
        "amount": amount,
        "status": "processed",
    }
    if currency is not None:
        entity["currency"] = currency
    return {
        "entity": "event",
        "event": "payment.refunded",
        "payload": {"refund": {"entity": entity}},
    }


@tag("orders")
class HeldFulfilmentGateTests(WebhookTestCase):
    """PR162-delta1 P1: a capture held for refund was never a sale, so no
    fulfilment step may move it toward shipped (no StockMovement exists)."""

    def _staff_client(self, username="held-gate-staff"):
        client = getattr(self, "_gate_client", None)
        if client is None:
            client = APIClient()
            client.force_authenticate(user=self.make_staff(username))
            self._gate_client = client
        return client

    def _fulfil(self, order):
        return self._staff_client().post(f"/api/v1/admin/orders/{order.id}/fulfill/")

    def _make_held(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        hold = self.hold_for(order, product, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        self.api_login()
        client_mock = self.razorpay_mock(order_id=order.razorpay_order_id)
        res = self._verify(order)
        self.assertEqual(res.status_code, 409, res.data)
        order.refresh_from_db()
        _assert_held_shape(self, order)
        return order, product, hold, client_mock

    def test_held_capture_is_refused_at_the_first_fulfil_step(self):
        order, _product, hold, _mock = self._make_held()

        first = self._fulfil(order)
        second = self._fulfil(order)

        self.assertEqual(first.status_code, 409, first.data)
        self.assertEqual(second.status_code, 409, second.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "captured")
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_partially_refunded_held_capture_still_cannot_ship(self):
        order, _product, _hold, _mock = self._make_held()
        self.deliver(
            _refund_body(refund_id="rfnd_POSTBIND", amount=20000),
            event_id="evt_POSTBIND",
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.status, "pending")

        first = self._fulfil(order)
        second = self._fulfil(order)

        self.assertEqual(first.status_code, 409, first.data)
        self.assertEqual(second.status_code, 409, second.data)
        order.refresh_from_db()
        self.assertNotEqual(order.status, "shipped")
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_shipped_precondition_rejects_held_after_the_pending_step(self):
        # The admin change form calls preconditions with the target already
        # set on the instance; the settlement audit must still refuse.
        from orders.state import precondition_failures

        order, _product, _hold, _mock = self._make_held()
        self.assertTrue(precondition_failures(order, "confirmed"))
        order.status = "confirmed"
        self.assertTrue(precondition_failures(order, "shipped"))
        order.status = "shipped"
        self.assertTrue(precondition_failures(order, "shipped"))

    def _make_sold(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)
        self.hold_for(order, product, quantity=2)
        self.api_login()
        self.razorpay_mock(order_id=order.razorpay_order_id)
        res = self._verify(order)
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        return order

    def test_normal_captured_order_still_ships(self):
        order = self._make_sold()

        res = self._fulfil(order)

        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_normal_partially_refunded_order_still_ships(self):
        order = self._make_sold()
        self.deliver(
            _refund_body(refund_id="rfnd_SOLDLEG", amount=20000),
            event_id="evt_SOLDLEG",
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.status, "confirmed")

        res = self._fulfil(order)

        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "shipped")

    def test_held_refund_completes_exactly_once_and_never_ships(self):
        from orders.refunds import issue_refund

        order, _product, _hold, client_mock = self._make_held()
        client_mock.refund.create.return_value = {
            "id": "rfnd_HELDGATE",
            "status": "processed",
        }
        staff = self.make_user("held-gate-refund-staff")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        request = RequestFactory().post("/")
        request.user = staff

        receipt = issue_refund(
            request,
            order_id=order.pk,
            reason="held capture refund",
            idempotency_key="heldgate1",
        )
        replay = issue_refund(
            request,
            order_id=order.pk,
            reason="held capture refund",
            idempotency_key="heldgate1",
        )

        self.assertEqual(replay.refund.pk, receipt.refund.pk)
        self.assertEqual(client_mock.refund.create.call_count, 1)
        self.assertEqual(
            Refund.objects.filter(order=order, status=Refund.Status.PROCESSED).count(),
            1,
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

        self._fulfil(order)
        denied = self._fulfil(order)
        self.assertEqual(denied.status_code, 409, denied.data)
        order.refresh_from_db()
        self.assertNotEqual(order.status, "shipped")
        self.assertEqual(StockMovement.objects.count(), 0)


@tag("orders")
class HeldBindRefundScaleTests(WebhookTestCase):
    """PR162-delta1 P2: a pre-bind refund entity that omits currency is
    rescaled at reconcile by the order's currency, not the store default."""

    def _held_bind_with_early_refund(
        self, *, currency, total, minor, refund_minor, refund_currency, username
    ):
        order = self.make_pending_order(
            total=total, gateway_order=f"order_{username}", username=username
        )
        Order.objects.filter(pk=order.pk).update(
            currency=currency, razorpay_order_minor_units=minor
        )
        order.refresh_from_db()
        product = self.add_item(order, quantity=4)
        self.hold_for(order, product, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        self.api_login(username)
        self.razorpay_mock(order_id=order.razorpay_order_id)
        self.deliver(
            _refund_body(
                refund_id=f"rfnd_{username}",
                amount=refund_minor,
                currency=refund_currency,
            ),
            event_id=f"evt_{username}",
        )
        res = self._verify(order)
        self.assertEqual(res.status_code, 409, res.data)
        order.refresh_from_db()
        return order

    def test_jpy_early_refund_without_currency_uses_order_scale(self):
        order = self._held_bind_with_early_refund(
            currency="JPY",
            total="1200",
            minor=1200,
            refund_minor=500,
            refund_currency=None,
            username="jpy-buyer",
        )

        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.amount, Decimal("500"))
        self.assertEqual(order.refundable_remaining, Decimal("700"))
        self.assertEqual(order.payment_status, "partially_refunded")

    def test_kwd_early_refund_without_currency_uses_order_scale(self):
        order = self._held_bind_with_early_refund(
            currency="KWD",
            total="1200.50",
            minor=1200500,
            refund_minor=500500,
            refund_currency=None,
            username="kwd-buyer",
        )

        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.amount, Decimal("500.50"))
        self.assertEqual(order.refundable_remaining, Decimal("700.00"))

    def test_inr_early_refund_without_currency_is_unchanged(self):
        order = self._held_bind_with_early_refund(
            currency="INR",
            total="1200.50",
            minor=120050,
            refund_minor=20000,
            refund_currency=None,
            username="inr-buyer",
        )

        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.amount, Decimal("200.00"))
        self.assertEqual(order.refundable_remaining, Decimal("1000.50"))

    def test_jpy_early_refund_with_currency_is_unchanged(self):
        order = self._held_bind_with_early_refund(
            currency="JPY",
            total="1200",
            minor=1200,
            refund_minor=500,
            refund_currency="JPY",
            username="jpy-explicit-buyer",
        )

        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.amount, Decimal("500"))
        self.assertEqual(order.refundable_remaining, Decimal("700"))


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class ConcurrentHeldBindTests(TransactionTestCase):
    """I-C7: verify-held racing the webhook leaves exactly one terminal shape.

    Two connections contend for the order row lock; whichever binds first
    wins and the loser takes its already-processed path, so the terminal
    shape is held (never sold, never double-bound) on PostgreSQL, whose row
    locks make the property real. Skipped elsewhere with that reason stated.
    """

    reset_sequences = True

    def test_ic7_concurrent_verify_held_and_webhook_leave_one_held_shape(self):
        if connection.vendor != "postgresql":
            self.skipTest(
                "I-C7 is a two-connection row-lock race; only PostgreSQL "
                "locks make the exactly-one-bind property real"
            )
        buyer = User.objects.create_user(
            username="ic7-buyer", password="S3cure-Passphrase!"
        )
        product = Product.objects.create(
            name="Race Cartwright",
            description="",
            price=Decimal("600.25"),
            size=50,
            stock=1,
            category="Floral",
        )
        order = Order.objects.create(
            user=buyer,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            razorpay_order_id="order_RACE9",
        )
        order.order_number = f"ORD-2026-{order.pk:08d}"
        order.save(update_fields=["order_number"])
        from orders.models import OrderItem

        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=product.price,
            quantity=2,
            subtotal=product.price * 2,
        )
        hold = StockReservation.objects.create(
            product=product,
            order=order,
            owner=buyer,
            quantity=2,
            status=StockReservation.Status.ACTIVE,
            expires_at=timezone.now() + timezone.timedelta(hours=1),
        )

        # The verify thread's provider fetch echoes a bound captured payment
        # for the mocked gateway order (same fake the suites use elsewhere).
        from unittest.mock import patch

        patcher = patch.object(razorpay, "Client")
        client_cls = patcher.start()
        self.addCleanup(patcher.stop)
        fake_client = client_cls.return_value
        fake_client.order.create.return_value = {"id": "order_RACE9"}
        fake_client.utility.verify_payment_signature.return_value = None

        def fake_fetch(payment_id, timeout=None):
            return {
                "id": payment_id,
                "order_id": "order_RACE9",
                "amount": 120050,
                "currency": "INR",
                "status": "captured",
            }

        fake_client.payment.fetch.side_effect = fake_fetch

        body = {
            "entity": "event",
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_RACE9",
                        "amount": 120050,
                        "currency": "INR",
                        "order_id": "order_RACE9",
                        "captured": True,
                        "status": "captured",
                    }
                }
            },
        }
        raw = json.dumps(body).encode("utf-8")
        signature = hmac.new(
            WEBHOOK_SECRET.encode("utf-8"), raw, hashlib.sha256
        ).hexdigest()

        barrier = threading.Barrier(3)
        results = {}
        errors = {}

        def run_verify():
            client = APIClient()
            client.force_authenticate(user=buyer)
            try:
                barrier.wait(timeout=10)
                res = client.post(
                    "/api/v1/store/orders/payment/verify/",
                    {
                        "order_id": order.id,
                        "razorpay_order_id": "order_RACE9",
                        "razorpay_payment_id": "pay_RACE9",
                        "razorpay_signature": "sig",
                    },
                    format="json",
                )
                results["verify"] = res.status_code
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors["verify"] = exc
            finally:
                connection.close()

        def run_webhook():
            client = APIClient()
            try:
                barrier.wait(timeout=10)
                res = client.post(
                    "/api/v1/webhooks/razorpay/",
                    data=raw,
                    content_type="application/json",
                    HTTP_X_RAZORPAY_EVENT_ID="evt_IC7",
                    HTTP_X_RAZORPAY_SIGNATURE=signature,
                )
                results["webhook"] = res.status_code
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors["webhook"] = exc
            finally:
                connection.close()

        verify_thread = threading.Thread(target=run_verify)
        webhook_thread = threading.Thread(target=run_webhook)
        verify_thread.start()
        webhook_thread.start()
        barrier.wait(timeout=10)
        verify_thread.join(timeout=30)
        webhook_thread.join(timeout=30)

        self.assertFalse(verify_thread.is_alive(), "verify thread hung")
        self.assertFalse(webhook_thread.is_alive(), "webhook thread hung")
        self.assertEqual(errors, {})
        self.assertEqual(results.get("webhook"), 200)

        # Exactly one terminal shape: held — bound, captured, unsold.
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_RACE9")
        self.assertIsNotNone(order.paid_at)
        self.assertEqual(order.razorpay_order_minor_units, 120050)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        product.refresh_from_db()
        self.assertEqual(product.stock, 1)
        self.assertEqual(StockMovement.objects.count(), 0)

        held_audits = AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_STOCK_CONFLICT
        )
        self.assertEqual(held_audits.count(), 1)
        self.assertEqual(held_audits.get().detail["settlement"], "held_for_refund")

    def test_ic8_concurrent_cancelled_captures_bind_exactly_once(self):
        # #86 S2/G4: two concurrent deliveries (distinct event ids) of one
        # captured payment for a cancelled order serialize on the order
        # lock; exactly one binds held, the loser takes the
        # already-captured path, and no second settlement audit appears.
        if connection.vendor != "postgresql":
            self.skipTest(
                "IC8 is a two-connection row-lock race; only PostgreSQL "
                "locks make the exactly-one-bind property real"
            )
        buyer = User.objects.create_user(
            username="ic8-buyer", password="S3cure-Passphrase!"
        )
        order = Order.objects.create(
            user=buyer,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            status="cancelled",
            razorpay_order_id="order_RACE8",
        )
        order.order_number = f"ORD-2026-{order.pk:08d}"
        order.save(update_fields=["order_number"])

        body = {
            "entity": "event",
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_RACE8",
                        "amount": 120050,
                        "currency": "INR",
                        "order_id": "order_RACE8",
                        "captured": True,
                        "status": "captured",
                    }
                }
            },
        }
        raw = json.dumps(body).encode("utf-8")
        signature = hmac.new(
            WEBHOOK_SECRET.encode("utf-8"), raw, hashlib.sha256
        ).hexdigest()

        barrier = threading.Barrier(3)
        results = {}
        errors = {}

        def run_delivery(name, event_id):
            client = APIClient()
            try:
                barrier.wait(timeout=10)
                res = client.post(
                    "/api/v1/webhooks/razorpay/",
                    data=raw,
                    content_type="application/json",
                    HTTP_X_RAZORPAY_EVENT_ID=event_id,
                    HTTP_X_RAZORPAY_SIGNATURE=signature,
                )
                results[name] = res.status_code
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors[name] = exc
            finally:
                connection.close()

        threads = [
            threading.Thread(target=run_delivery, args=("first", "evt_IC8A")),
            threading.Thread(target=run_delivery, args=("second", "evt_IC8B")),
        ]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=10)
        for thread in threads:
            thread.join(timeout=30)

        for thread in threads:
            self.assertFalse(thread.is_alive(), "delivery thread hung")
        self.assertEqual(errors, {})
        self.assertEqual(results, {"first": 200, "second": 200})

        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_RACE8")
        self.assertIsNotNone(order.paid_at)
        self.assertIsNotNone(order.held_for_refund_at)
        self.assertEqual(order.razorpay_order_minor_units, 120050)
        # Identical signed payloads collapse on the dedup_key: exactly one
        # recorded delivery (REFUSED), whichever thread inserted it.
        self.assertEqual(
            PaymentEvent.objects.filter(outcome=PaymentEvent.Outcome.REFUSED).count(),
            1,
        )
        held_audits = AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
            detail__settlement="held_for_refund",
        )
        self.assertEqual(held_audits.count(), 1)
        self.assertEqual(
            held_audits.get().detail["reason"], "capture_transition_refused"
        )
