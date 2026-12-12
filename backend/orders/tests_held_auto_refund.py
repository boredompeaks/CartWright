"""#86 held-capture auto-refund subscriber (flag default OFF).

Invariant: flag ON -> exactly one provider refund for the held amount;
replays never double-refund; flag OFF -> alert-only, state unchanged.
Literals: fixture order totals 1200.50 INR (120050 minor), pay_TEST9.
"""

from decimal import Decimal
from pathlib import Path

import razorpay
from django.conf import settings as dj_settings
from django.test import SimpleTestCase, override_settings, tag

from orders import lifecycle
from orders.held_auto_refund import auto_refund_held_capture, register
from orders.lifecycle import LifecycleEvent
from orders.models import Order, Refund
from orders.state import precondition_failures
from orders.tests_webhooks import WebhookTestCase
from products.models import products

HELD = "payment.capture_held"


def _event(order_pk, gateway="pay_TEST9", amount_minor=120050):
    return LifecycleEvent(HELD, order_pk, gateway, amount_minor, "verify_stock")


@tag("orders")
class SettingsDefaultTests(SimpleTestCase):
    def test_flag_default_is_false_and_env_name_is_pinned(self):
        self.assertIs(dj_settings.PAYMENT_HELD_CAPTURE_AUTO_REFUND, False)
        source = (Path(dj_settings.BASE_DIR) / "config" / "settings.py").read_text()
        self.assertIn('_env_bool("PAYMENT_HELD_CAPTURE_AUTO_REFUND", False)', source)


@tag("orders")
class RegistrationTests(WebhookTestCase):
    def test_ready_registers_subscriber_under_literal_event(self):
        from django.apps import apps

        lifecycle._HOOKS.clear()
        self.addCleanup(lifecycle._HOOKS.clear)
        apps.get_app_config("orders").ready()
        self.assertEqual(lifecycle.hooks_for(HELD), (auto_refund_held_capture,))
        register()  # idempotent: registry dedupes per (event, hook)
        self.assertEqual(lifecycle.hooks_for(HELD), (auto_refund_held_capture,))


@tag("orders")
class HeldAutoRefundTests(WebhookTestCase):
    def setUp(self):
        super().setUp()
        register()

    def _stock_held_via_verify(self, *, flag=True):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        self.hold_for(order, product, quantity=4)
        products.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        self.api_login()
        client_mock = self.razorpay_mock(order_id=order.razorpay_order_id)
        client_mock.refund.create.return_value = {"id": "rfnd_AUTO1"}
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=flag):
            with self.captureOnCommitCallbacks(execute=True):
                res = self._verify(order)
        self.assertEqual(res.status_code, 409, res.data)
        return order, client_mock

    def test_flag_off_zero_provider_calls_state_unchanged(self):
        order, client_mock = self._stock_held_via_verify(flag=False)
        client_mock.refund.create.assert_not_called()
        self.assertEqual(Refund.objects.count(), 0)
        order.refresh_from_db()
        self.assertEqual(
            (
                order.status,
                order.payment_status,
                order.razorpay_payment_id,
                order.razorpay_order_minor_units,
                order.refunded_at,
                order.fulfilment_status,
            ),
            ("pending", "captured", "pay_TEST9", 120050, None, "unfulfilled"),
        )

    def test_flag_off_direct_call_is_byte_identical_noop(self):
        order, client_mock = self._stock_held_via_verify(flag=False)
        before = Refund.objects.count()
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=False):
            auto_refund_held_capture(_event(order.pk))
        client_mock.refund.create.assert_not_called()
        self.assertEqual(Refund.objects.count(), before)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNone(order.refunded_at)

    def test_flag_on_exactly_one_refund_literal_amount_and_key(self):
        settled_seen = []
        lifecycle.register_lifecycle_hook("refund.settled", settled_seen.append)
        order, client_mock = self._stock_held_via_verify(flag=True)
        self.assertEqual(len(settled_seen), 1)
        self.assertEqual(settled_seen[0].event, "refund.settled")
        self.assertEqual(settled_seen[0].order_pk, order.pk)
        self.assertEqual(settled_seen[0].gateway_payment_id, "pay_TEST9")
        self.assertEqual(settled_seen[0].amount_minor, 120050)
        self.assertEqual(settled_seen[0].source, "held_capture_auto_refund")
        refund = Refund.objects.get(order=order)
        client_mock.refund.create.assert_called_once_with(
            {"payment_id": "pay_TEST9", "amount": 120050},
            headers={"X-Refund-Idempotency": f"refund-{refund.pk}-order-{order.pk}"},
            timeout=10,
        )
        self.assertEqual(refund.amount, Decimal("1200.50"))
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_AUTO1")
        self.assertEqual(refund.idempotency_key, f"held-capture-{order.pk}-pay_TEST9")
        self.assertEqual(refund.reason, "Held capture auto-refund")
        self.assertIsNone(refund.actor_id)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.fulfilment_status, "unfulfilled")
        self.assertIsNotNone(order.refunded_at)
        self.assertEqual(
            precondition_failures(order, "shipped"),
            ["payment must be captured (is 'refunded')"],
        )

    def test_flag_on_amount_is_remaining_not_event_minor(self):
        # Event amount_minor disagrees with the order total; the seam's
        # remaining balance (order total less settled) is authoritative.
        order, client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            auto_refund_held_capture(_event(order.pk, amount_minor=1))
        client_mock.refund.create.assert_called_once()
        self.assertEqual(
            client_mock.refund.create.call_args.args[0],
            {"payment_id": "pay_TEST9", "amount": 120050},
        )

    def test_duplicate_emit_never_double_refunds(self):
        order, client_mock = self._stock_held_via_verify(flag=True)
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            auto_refund_held_capture(_event(order.pk))
            auto_refund_held_capture(_event(order.pk))
        self.assertEqual(client_mock.refund.create.call_count, 1)
        self.assertEqual(Refund.objects.count(), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_provider_refusal_loud_no_half_state_retry_succeeds(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        self.hold_for(order, product, quantity=4)
        products.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        self.api_login()
        client_mock = self.razorpay_mock(order_id=order.razorpay_order_id)
        client_mock.refund.create.side_effect = razorpay.errors.BadRequestError(
            "provider says no"
        )
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self.assertLogs("orders.held_auto_refund", level="CRITICAL") as logs:
                with self.captureOnCommitCallbacks(execute=True):
                    res = self._verify(order)
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(
            logs.output,
            [
                "CRITICAL:orders.held_auto_refund:Held-capture auto-refund "
                f"gateway failure for order {order.pk} (payment pay_TEST9): "
                "RefundGatewayRefused: BadRequestError: provider says no"
            ],
        )
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.status, Refund.Status.FAILED)
        self.assertEqual(refund.failure_code, Refund.FailureCode.PROVIDER_REFUSED)
        self.assertEqual(refund.amount, Decimal("1200.50"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNone(order.refunded_at)
        # Retry (re-emit) reuses the FAILED row in place and succeeds.
        client_mock.refund.create.side_effect = None
        client_mock.refund.create.return_value = {"id": "rfnd_AUTO2"}
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            auto_refund_held_capture(_event(order.pk))
        self.assertEqual(client_mock.refund.create.call_count, 2)
        self.assertEqual(Refund.objects.count(), 1)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_AUTO2")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_exhausted_balance_refused_loud_no_second_provider_call(self):
        order, client_mock = self._stock_held_via_verify(flag=True)
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self.assertLogs("orders.held_auto_refund", level="CRITICAL") as logs:
                auto_refund_held_capture(_event(order.pk, gateway="pay_OTHER9"))
        self.assertEqual(
            logs.output,
            [
                "CRITICAL:orders.held_auto_refund:Held-capture auto-refund "
                f"refused for order {order.pk} (payment pay_OTHER9): "
                "Order has no refundable balance left [conflict]"
            ],
        )
        self.assertEqual(client_mock.refund.create.call_count, 1)
        self.assertEqual(Refund.objects.count(), 1)

    def test_missing_order_pk_loud_no_provider_call(self):
        order, client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self.assertLogs("orders.held_auto_refund", level="CRITICAL") as logs:
                auto_refund_held_capture(_event(None))
        self.assertEqual(
            logs.output,
            [
                "CRITICAL:orders.held_auto_refund:Held-capture auto-refund: "
                "no order pk (payment pay_TEST9)."
            ],
        )
        client_mock.refund.create.assert_not_called()
        self.assertEqual(Refund.objects.count(), 0)

    def test_auto_refunded_held_cannot_be_confirmed_but_can_be_cancelled(self):
        order, _client_mock = self._stock_held_via_verify(flag=True)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(
            precondition_failures(order, "confirmed"),
            ["payment is held for refund and cannot be fulfilled"],
        )
        self.assertEqual(precondition_failures(order, "cancelled"), [])
        support = self.make_user("held-auto-support")
        from django.contrib.auth.models import Group

        from common.roles import ROLE_SUPPORT

        support.groups.add(Group.objects.get_or_create(name=ROLE_SUPPORT)[0])
        client = self.fresh_client()
        client.force_authenticate(support)
        res = client.post(f"/api/admin/orders/{order.id}/fulfill/", {})
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(
            res.data["details"]["preconditions"],
            ["payment is held for refund and cannot be fulfilled"],
        )
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")

    def test_sold_order_with_stale_marker_still_confirms(self):
        from datetime import timedelta

        from django.utils import timezone

        from common.models import AuditEvent
        from products.models import StockReservation

        base = self.make_pending_order()
        product = self.add_item(base, quantity=1)
        order = Order.objects.create(
            user=base.user,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            payment_status="refunded",
            razorpay_payment_id="pay_SOLDMK1",
            paid_at=timezone.now(),
        )
        StockReservation.objects.create(
            product=product,
            order=order,
            owner=order.user,
            quantity=1,
            status=StockReservation.Status.CONVERTED,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        AuditEvent.record(
            "payment.stock_conflict",
            order=order,
            detail={"settlement": "held_for_refund"},
        )
        self.assertEqual(precondition_failures(order, "confirmed"), [])

    def test_webhook_held_path_also_auto_refunds(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        products.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        client_mock = self.razorpay_mock(order_id=order.razorpay_order_id)
        client_mock.refund.create.return_value = {"id": "rfnd_AUTOWH"}
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self.captureOnCommitCallbacks(execute=True):
                res = self.deliver(self.capture_event(order), event_id="evt_AUTOWH1")
        self.assertEqual(res.status_code, 200, res.data)
        client_mock.refund.create.assert_called_once()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.status, "pending")
