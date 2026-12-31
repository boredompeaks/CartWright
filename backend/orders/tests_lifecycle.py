"""P2 lifecycle hooks: registry contract (I-L1..L4) + one pin per vocabulary
event at its emit site. Hooks are registered under hand-written literal event
names, never the module constants, so a renamed constant cannot pass."""

from dataclasses import FrozenInstanceError, is_dataclass
from decimal import Decimal

from django.db import transaction
from django.test import RequestFactory, TransactionTestCase, tag

from orders import lifecycle
from orders.lifecycle import LifecycleEvent
from orders.models import Order
from orders.tests_webhooks import WebhookTestCase
from products.models import Product


def _payload(event="payment.verified", order_pk=42):
    return LifecycleEvent(
        event=event,
        order_pk=order_pk,
        gateway_payment_id="pay_LIFE1",
        amount_minor=100,
        source="test",
    )


class _RegistryCleanup:
    def setUp(self):
        super().setUp()
        lifecycle._HOOKS.clear()
        self.addCleanup(lifecycle._HOOKS.clear)


@tag("orders")
class LifecycleRegistryTests(_RegistryCleanup, TransactionTestCase):
    def test_vocabulary_constants_are_the_dotted_literals(self):
        self.assertEqual(lifecycle.ORDER_SALE_COMMITTED, "order.sale_committed")
        self.assertEqual(lifecycle.PAYMENT_CAPTURE_HELD, "payment.capture_held")
        self.assertEqual(lifecycle.PAYMENT_CAPTURE_REFUSED, "payment.capture_refused")
        self.assertEqual(lifecycle.PAYMENT_VERIFIED, "payment.verified")
        self.assertEqual(lifecycle.REFUND_SETTLED, "refund.settled")
        self.assertEqual(lifecycle.WEBHOOK_RECORDED, "webhook.recorded")

    def test_il2_double_register_runs_once(self):
        calls = []
        lifecycle.register_lifecycle_hook("payment.verified", calls.append)
        lifecycle.register_lifecycle_hook("payment.verified", calls.append)
        emit_payload = _payload()
        with transaction.atomic():
            lifecycle.emit("payment.verified", emit_payload)
        self.assertEqual(calls, [emit_payload])

    def test_hooks_fire_only_after_commit_not_inside(self):
        calls = []
        lifecycle.register_lifecycle_hook("payment.verified", calls.append)
        with transaction.atomic():
            lifecycle.emit("payment.verified", _payload())
            self.assertEqual(calls, [])
        self.assertEqual(len(calls), 1)

    def test_il3_rolled_back_transaction_fires_nothing(self):
        calls = []
        lifecycle.register_lifecycle_hook("payment.verified", calls.append)
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                lifecycle.emit("payment.verified", _payload())
                raise RuntimeError("rollback")
        self.assertEqual(calls, [])

    def test_emit_outside_transaction_fires_immediately(self):
        calls = []
        lifecycle.register_lifecycle_hook("payment.verified", calls.append)
        lifecycle.emit("payment.verified", _payload())
        self.assertEqual(len(calls), 1)

    def test_unregistered_event_emit_is_noop_no_error(self):
        calls = []
        lifecycle.register_lifecycle_hook("payment.verified", calls.append)
        with transaction.atomic():
            lifecycle.emit("refund.settled", _payload(event="refund.settled"))
        self.assertEqual(calls, [])
        self.assertEqual(lifecycle.hooks_for("refund.settled"), ())

    def test_hook_for_other_event_not_called_and_registration_order(self):
        calls = []
        lifecycle.register_lifecycle_hook("refund.settled", lambda p: calls.append("r"))
        lifecycle.register_lifecycle_hook(
            "payment.verified", lambda p: calls.append("first")
        )
        lifecycle.register_lifecycle_hook(
            "payment.verified", lambda p: calls.append("second")
        )
        self.assertEqual(
            [h.__name__ for h in lifecycle.hooks_for("payment.verified")],
            ["<lambda>", "<lambda>"],
        )
        with transaction.atomic():
            lifecycle.emit("payment.verified", _payload())
        self.assertEqual(calls, ["first", "second"])

    def test_raising_hook_logged_swallowed_and_later_hooks_run(self):
        calls = []

        def boom(payload):
            raise ValueError("kaboom")

        lifecycle.register_lifecycle_hook("payment.verified", boom)
        lifecycle.register_lifecycle_hook("payment.verified", calls.append)
        with self.assertLogs("orders.lifecycle", level="ERROR") as logs:
            with transaction.atomic():
                lifecycle.emit("payment.verified", _payload())
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            logs.output[0].splitlines()[0],
            "ERROR:orders.lifecycle:Lifecycle hook failed: payment.verified order 42",
        )
        self.assertIn("ValueError: kaboom", "\n".join(logs.output))

    def test_il4_payload_is_frozen_scalars_only(self):
        payload = _payload()
        self.assertTrue(is_dataclass(payload))
        self.assertIs(type(payload.event), str)
        self.assertIs(type(payload.order_pk), int)
        self.assertIs(type(payload.gateway_payment_id), str)
        self.assertIs(type(payload.amount_minor), int)
        self.assertIs(type(payload.source), str)
        with self.assertRaises(FrozenInstanceError):
            payload.order_pk = 7
        bare = LifecycleEvent(
            event="webhook.recorded",
            order_pk=None,
            gateway_payment_id=None,
            amount_minor=None,
            source="webhook",
        )
        self.assertIsNone(bare.order_pk)
        self.assertIsNone(bare.gateway_payment_id)
        self.assertIsNone(bare.amount_minor)


@tag("orders")
class LifecycleSiteTests(_RegistryCleanup, WebhookTestCase):
    def _collect(self, event):
        seen = []
        lifecycle.register_lifecycle_hook(event, seen.append)
        return seen

    def _assert_payload(self, payload, *, event, order_pk, gateway, amount, source):
        self.assertEqual(payload.event, event)
        self.assertEqual(payload.order_pk, order_pk)
        self.assertIs(type(payload.order_pk), int)
        self.assertEqual(payload.gateway_payment_id, gateway)
        self.assertEqual(payload.amount_minor, amount)
        self.assertEqual(payload.source, source)
        self.assertIs(type(payload.source), str)

    def _sold_order(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)
        self.hold_for(order, product, quantity=2)
        order.razorpay_order_minor_units = 120050
        order.save(update_fields=["razorpay_order_minor_units"])
        return order

    def test_verify_success_fires_sale_committed_and_verified(self):
        order = self._sold_order()
        sale_seen = self._collect("order.sale_committed")
        verified_seen = self._collect("payment.verified")
        self.api_login()
        self.razorpay_mock(order_id=order.razorpay_order_id)
        with self.captureOnCommitCallbacks(execute=True):
            res = self._verify(order)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(sale_seen), 1)
        self._assert_payload(
            sale_seen[0],
            event="order.sale_committed",
            order_pk=order.pk,
            gateway=None,
            amount=120050,
            source="commit_order_sale",
        )
        self.assertEqual(len(verified_seen), 1)
        self._assert_payload(
            verified_seen[0],
            event="payment.verified",
            order_pk=order.pk,
            gateway="pay_TEST9",
            amount=120050,
            source="verify_payment",
        )

    def test_il1_raising_hook_money_still_commits(self):
        order = self._sold_order()

        def boom(payload):
            raise ValueError("agency hook down")

        seen = []
        lifecycle.register_lifecycle_hook("payment.verified", boom)
        lifecycle.register_lifecycle_hook("payment.verified", seen.append)
        self.api_login()
        self.razorpay_mock(order_id=order.razorpay_order_id)
        with self.assertLogs("orders.lifecycle", level="ERROR") as logs:
            with self.captureOnCommitCallbacks(execute=True):
                res = self._verify(order)
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(len(seen), 1)
        self.assertEqual(
            logs.output[0].splitlines()[0],
            f"ERROR:orders.lifecycle:Lifecycle hook failed: payment.verified "
            f"order {order.pk}",
        )

    def test_verify_stock_refusal_fires_capture_held(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        self.hold_for(order, product, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        order.razorpay_order_minor_units = 120050
        order.save(update_fields=["razorpay_order_minor_units"])
        held_seen = self._collect("payment.capture_held")
        self.api_login()
        self.razorpay_mock(order_id=order.razorpay_order_id)
        with self.captureOnCommitCallbacks(execute=True):
            res = self._verify(order)
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(len(held_seen), 1)
        self._assert_payload(
            held_seen[0],
            event="payment.capture_held",
            order_pk=order.pk,
            gateway="pay_TEST9",
            amount=120050,
            source="verify_stock",
        )

    def test_provider_mismatch_fires_capture_refused(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=1)
        self.hold_for(order, product, quantity=1)
        order.razorpay_order_minor_units = 120050
        order.save(update_fields=["razorpay_order_minor_units"])
        refused_seen = self._collect("payment.capture_refused")
        self.api_login()
        client_mock = self.razorpay_mock(order_id=order.razorpay_order_id)
        client_mock.payment.fetch.return_value = {
            "id": "pay_TEST9",
            "order_id": order.razorpay_order_id,
            "amount": 1,
            "currency": "INR",
            "status": "captured",
        }
        with self.captureOnCommitCallbacks(execute=True):
            res = self._verify(order)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(len(refused_seen), 1)
        self._assert_payload(
            refused_seen[0],
            event="payment.capture_refused",
            order_pk=order.pk,
            gateway="pay_TEST9",
            amount=120050,
            source="amount_mismatch",
        )

    def test_webhook_capture_fires_webhook_recorded(self):
        order = self.make_pending_order()
        self.add_item(order, quantity=2)
        recorded_seen = self._collect("webhook.recorded")
        with self.captureOnCommitCallbacks(execute=True):
            res = self.deliver(self.capture_event(order), event_id="evt_LIFE1")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(recorded_seen), 1)
        self._assert_payload(
            recorded_seen[0],
            event="webhook.recorded",
            order_pk=order.pk,
            gateway="pay_TEST9",
            amount=None,
            source="payment.captured",
        )

    def test_webhook_stock_refusal_fires_capture_held(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        held_seen = self._collect("payment.capture_held")
        with self.captureOnCommitCallbacks(execute=True):
            res = self.deliver(self.capture_event(order), event_id="evt_LIFE2")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(held_seen), 1)
        self._assert_payload(
            held_seen[0],
            event="payment.capture_held",
            order_pk=order.pk,
            gateway="pay_TEST9",
            amount=120050,
            source="webhook_stock",
        )

    def test_sale_committed_carries_preset_gateway_payment_id(self):
        # Direct writer call: both capture paths bind the payment id only
        # after the sale commits, but a preset id must ride the payload.
        from orders.inventory import commit_order_sale

        order = self.make_pending_order()
        product = self.add_item(order, quantity=1)
        self.hold_for(order, product, quantity=1)
        Order.objects.filter(pk=order.pk).update(
            razorpay_payment_id="pay_PRESET1", razorpay_order_minor_units=120050
        )
        order.refresh_from_db()
        sale_seen = self._collect("order.sale_committed")
        with self.captureOnCommitCallbacks(execute=True):
            commit_order_sale(order)
        self.assertEqual(len(sale_seen), 1)
        self._assert_payload(
            sale_seen[0],
            event="order.sale_committed",
            order_pk=order.pk,
            gateway="pay_PRESET1",
            amount=120050,
            source="commit_order_sale",
        )

    def test_webhook_transition_refusal_fires_capture_held(self):
        # #86 S2/G4: a capture refused by the status machine still binds held,
        # and its lifecycle payload names the refusing surface.
        order = self.make_pending_order()
        order.status = "cancelled"
        order.cancelled_at = order.created_at
        order.save(update_fields=["status", "cancelled_at"])
        held_seen = self._collect("payment.capture_held")
        with self.captureOnCommitCallbacks(execute=True):
            res = self.deliver(self.capture_event(order), event_id="evt_LIFE4")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(held_seen), 1)
        self._assert_payload(
            held_seen[0],
            event="payment.capture_held",
            order_pk=order.pk,
            gateway="pay_TEST9",
            amount=120050,
            source="webhook_transition_refused",
        )

    def test_webhook_coupon_refusal_fires_capture_held(self):
        order = self.make_pending_order()
        coupon = self.make_coupon(code="LIFECOUP", usage_limit=1, used_count=1)
        self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)
        held_seen = self._collect("payment.capture_held")
        with self.captureOnCommitCallbacks(execute=True):
            res = self.deliver(self.capture_event(order), event_id="evt_LIFE3")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(held_seen), 1)
        self._assert_payload(
            held_seen[0],
            event="payment.capture_held",
            order_pk=order.pk,
            gateway="pay_TEST9",
            amount=120050,
            source="webhook_coupon",
        )

    def test_refund_settled_fires(self):
        from orders.refunds import issue_refund

        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        self.hold_for(order, product, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        order.razorpay_order_minor_units = 120050
        order.save(update_fields=["razorpay_order_minor_units"])
        self.api_login()
        client_mock = self.razorpay_mock(order_id=order.razorpay_order_id)
        res = self._verify(order)
        self.assertEqual(res.status_code, 409, res.data)
        client_mock.refund.create.return_value = {
            "id": "rfnd_LIFE1",
            "status": "processed",
        }
        staff = self.make_user("lifecycle-refund-staff")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        request = RequestFactory().post("/")
        request.user = staff
        settled_seen = self._collect("refund.settled")
        with self.captureOnCommitCallbacks(execute=True):
            receipt = issue_refund(
                request,
                order_id=order.pk,
                reason="lifecycle pin",
                idempotency_key="liferefund1",
            )
        self.assertEqual(receipt.refund.amount, Decimal("1200.50"))
        self.assertEqual(len(settled_seen), 1)
        self._assert_payload(
            settled_seen[0],
            event="refund.settled",
            order_pk=order.pk,
            gateway="pay_TEST9",
            amount=120050,
            source="API",
        )
