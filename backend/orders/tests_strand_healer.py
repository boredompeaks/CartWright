"""D2 strand healer invariants (#348, parent #86).

The healer must resolve a captured payment exactly once: through the same
locked sale writer the webhook uses, or held-for-refund when the sale cannot
legally commit. Hand-written literals throughout; the fixture order totals
1200.50 INR = 120050 minor units.

Concurrency cases are two-connection races and only mean anything on
PostgreSQL, so they skip themselves with that reason elsewhere.
"""

import threading
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import razorpay
from django.conf import settings as dj_settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings, tag
from django.utils import timezone

from common.models import AuditEvent
from orders import tasks as orders_tasks
from orders.management.commands import heal_stranded_captures as heal_command
from orders.models import Order, OrderItem, PaymentEvent, Refund
from orders.strand_healer import (
    HealSummary,
    _candidate_orders,
    _healer_event_id,
    _resolution_for,
    heal_stranded_captures,
)
from orders.tasks import heal_stranded_captures as heal_task
from orders.tests_webhooks import WebhookTestCase
from orders.webhooks import _dedup_key, _minimised_payload
from products.models import Product, StockMovement, StockReservation


def _payment_item(
    payment_id="pay_HEAL1",
    order_id="order_HEAL1",
    amount=120050,
    currency="INR",
    status="captured",
):
    return {
        "entity": "payment",
        "id": payment_id,
        "order_id": order_id,
        "amount": amount,
        "currency": currency,
        "status": status,
        "captured": status == "captured",
    }


def _collection(*items):
    return {"entity": "collection", "count": len(items), "items": list(items)}


def _recorded_event(order, body, *, event_id="evt_RECORDED1", outcome=None):
    return PaymentEvent.objects.create(
        event_id=event_id,
        dedup_key=_dedup_key(body),
        event_type="payment.captured",
        payload=_minimised_payload(body),
        order=order,
        gateway_payment_id=body["payload"]["payment"]["entity"]["id"],
        amount=Decimal("1200.50"),
        outcome=outcome or PaymentEvent.Outcome.RECORDED,
    )


@tag("orders")
@override_settings(STRAND_HEAL_MIN_AGE_SECONDS=0)
class StrandHealerProviderProbeTests(WebhookTestCase):
    """The missed-webhook case: no local row, the gateway order is the key."""

    def _stranded(self, *, total="1200.50", gateway_order="order_HEAL1"):
        order = self.make_pending_order(
            total=total, gateway_order=gateway_order, username="stranded"
        )
        product = self.add_item(order, quantity=2)
        self.hold_for(order, product, quantity=2)
        return order, product

    def _gateway(self, *items):
        client = self.razorpay_mock()
        client.order.payments.return_value = _collection(*items)
        return client

    def test_missed_webhook_capture_is_healed_to_paid_exactly_once(self):
        order, product = self._stranded()
        self._gateway(_payment_item())

        summary = heal_stranded_captures()

        self.assertEqual((summary.probed, summary.sold), (1, 1))
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_HEAL1")
        self.assertIsNotNone(order.paid_at)
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="healer:pay_HEAL1").outcome,
            PaymentEvent.Outcome.APPLIED,
        )
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_STRAND_HEALED
            ).count(),
            1,
        )

    def test_second_run_is_a_no_op(self):
        order, product = self._stranded()
        self._gateway(_payment_item())
        heal_stranded_captures()

        again = heal_stranded_captures()

        self.assertEqual((again.sold, again.held, again.unresolved), (0, 0, 0))
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)
        self.assertEqual(PaymentEvent.objects.count(), 1)

    def test_late_webhook_for_the_healed_payment_is_a_duplicate(self):
        order, product = self._stranded()
        self._gateway(_payment_item())
        heal_stranded_captures()

        res = self.deliver(
            self.capture_event(order, payment_id="pay_HEAL1"), event_id="evt_LATE1"
        )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["status"], "duplicate")
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(PaymentEvent.objects.count(), 1)

    def test_two_captured_payments_sell_once_and_flag_the_second(self):
        order, _product = self._stranded()
        self._gateway(
            _payment_item(payment_id="pay_FIRST"),
            _payment_item(payment_id="pay_SECOND"),
        )

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual((summary.sold, summary.unresolved), (1, 1))
        order.refresh_from_db()
        self.assertEqual(order.razorpay_payment_id, "pay_FIRST")
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_probe_is_bounded_and_cooled_down(self):
        self._stranded()
        client = self._gateway()  # no payments at all

        heal_stranded_captures()
        heal_stranded_captures()

        # Second pass: the cooldown marker (not a second gateway read).
        self.assertEqual(client.order.payments.call_count, 1)

    def test_provider_unavailable_alerts_and_leaves_the_order_pending(self):
        order, product = self._stranded()
        client = self._gateway()
        client.order.payments.side_effect = RuntimeError("gateway down")

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual(summary.probe_failed, 1)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ("pending", "pending"))
        product.refresh_from_db()
        self.assertEqual(product.stock, 10)
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("stranded", mail.outbox[0].subject.lower())

    def test_maintenance_defers_the_pass_and_probes_nothing(self):
        from django.apps import apps

        row = apps.get_model("ops", "SiteSettings").load()
        row.maintenance_mode = True
        row.save()
        order, _product = self._stranded()
        client = self._gateway(_payment_item())

        summary = heal_stranded_captures()

        self.assertEqual(summary.deferred, 1)
        self.assertEqual(client.order.payments.call_count, 0)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ("pending", "pending"))

    def test_order_age_window_bounds_probing(self):
        order, _product = self._stranded()
        now = timezone.now()
        Order.objects.filter(pk=order.pk).update(created_at=now - timedelta(days=8))
        self.assertNotIn(order.pk, [row.pk for row in _candidate_orders(now)])
        Order.objects.filter(pk=order.pk).update(created_at=now - timedelta(days=1))
        self.assertIn(order.pk, [row.pk for row in _candidate_orders(now)])

    def test_one_missing_gateway_key_disables_the_probe(self):
        self._stranded()
        client = self._gateway(_payment_item())

        with override_settings(RAZORPAY_KEY_SECRET=""):
            summary = heal_stranded_captures()

        self.assertEqual(client.order.payments.call_count, 0)
        self.assertEqual(summary.skipped, 1)

    def test_unknown_gateway_order_is_cooled_without_selling(self):
        order, _product = self._stranded()
        client = self._gateway()
        client.order.payments.side_effect = razorpay.errors.BadRequestError("nope")

        first = heal_stranded_captures()
        second = heal_stranded_captures()

        self.assertEqual(first.probed, 1)
        self.assertEqual(second.skipped, 1)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ("pending", "pending"))
        self.assertEqual(PaymentEvent.objects.count(), 0)

    def test_refunded_gateway_payment_is_flagged_not_sold(self):
        order, _product = self._stranded()
        self._gateway(_payment_item(status="refunded"))

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual((summary.sold, summary.unresolved), (0, 1))
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ("pending", "pending"))
        self.assertEqual(PaymentEvent.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 1)

    def test_payment_for_another_order_is_never_applied(self):
        order, _product = self._stranded()
        self._gateway(_payment_item(order_id="order_SOMEONE_ELSE"))

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual((summary.sold, summary.unresolved), (0, 1))
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ("pending", "pending"))
        self.assertEqual(PaymentEvent.objects.count(), 0)

    def test_partial_refund_at_gateway_is_not_sold(self):
        order, _product = self._stranded()
        item = _payment_item()
        item.update(amount_refunded=30000, refund_status="partial")
        self._gateway(item)

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual((summary.sold, summary.unresolved), (0, 1))
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ("pending", "pending"))
        self.assertEqual(PaymentEvent.objects.count(), 0)
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(STRAND_HEAL_SCAN_BATCH=2, STRAND_HEAL_PROBE_BATCH=2)
    def test_cursor_rotates_past_a_page_of_cooled_orders(self):
        first = self.make_pending_order(username="rot1", gateway_order="order_ROT1")
        second = self.make_pending_order(username="rot2", gateway_order="order_ROT2")
        third = self.make_pending_order(username="rot3", gateway_order="order_ROT3")
        product = self.add_item(third, quantity=2)
        self.hold_for(third, product, quantity=2)
        client = self.razorpay_mock()

        def payments(gateway_order_id, *_args, **_kwargs):
            if gateway_order_id == "order_ROT3":
                return _collection(_payment_item(order_id="order_ROT3"))
            return _collection()

        client.order.payments.side_effect = payments

        first_pass = heal_stranded_captures()
        third.refresh_from_db()
        self.assertEqual(first_pass.scanned, 2)
        self.assertEqual(third.status, "pending")

        second_pass = heal_stranded_captures()
        third.refresh_from_db()
        self.assertEqual(second_pass.sold, 1)
        self.assertEqual(third.status, "confirmed")
        self.assertEqual(
            StockMovement.objects.filter(order=third).count(),
            1,
        )
        self.assertEqual(StockMovement.objects.filter(order=first).count(), 0)
        self.assertEqual(StockMovement.objects.filter(order=second).count(), 0)

    @override_settings(STRAND_HEAL_MAX_PAYMENTS_PER_ORDER=1)
    def test_captured_payments_beyond_the_cap_are_reported_not_dropped(self):
        order, _product = self._stranded()
        self._gateway(
            _payment_item(payment_id="pay_CAP_A"),
            _payment_item(payment_id="pay_CAP_B"),
        )

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual((summary.sold, summary.unresolved), (1, 1))
        order.refresh_from_db()
        self.assertEqual(order.razorpay_payment_id, "pay_CAP_A")
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(STRAND_HEAL_SCAN_BATCH=4, STRAND_HEAL_PROBE_BATCH=2)
    def test_probe_budget_exhaustion_resumes_at_the_first_unprobed(self):
        for index in range(4):
            self.make_pending_order(
                username=f"fair{index}", gateway_order=f"order_FAIR{index}"
            )
        client = self.razorpay_mock()
        client.order.payments.return_value = _collection()

        heal_stranded_captures()
        heal_stranded_captures()

        called = {call.args[0] for call in client.order.payments.call_args_list}
        self.assertEqual(
            called,
            {"order_FAIR0", "order_FAIR1", "order_FAIR2", "order_FAIR3"},
        )

    @override_settings(STRAND_HEAL_MAX_PAYMENTS_PER_ORDER=1)
    def test_refunded_attempt_does_not_take_the_capture_slot(self):
        order, _product = self._stranded()
        refunded = _payment_item(payment_id="pay_REFUNDED")
        refunded.update(amount_refunded=30000, refund_status="partial")
        self._gateway(refunded, _payment_item(payment_id="pay_CLEAN"))

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual((summary.sold, summary.unresolved), (1, 1))
        order.refresh_from_db()
        self.assertEqual(order.razorpay_payment_id, "pay_CLEAN")
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)

    def test_metrics_line_names_the_counts(self):
        self._stranded()
        self._gateway(_payment_item())

        with self.assertLogs("orders.strand_healer", level="INFO") as logs:
            heal_stranded_captures()

        metrics = [line for line in logs.output if "strand healer metrics" in line]
        self.assertEqual(len(metrics), 1)
        self.assertIn("'sold': 1", metrics[0])

    def test_authorized_money_is_not_sold(self):
        order, _product = self._stranded()
        self._gateway(_payment_item(status="authorized"))

        summary = heal_stranded_captures()

        self.assertEqual(summary.sold, 0)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ("pending", "pending"))
        self.assertEqual(PaymentEvent.objects.count(), 0)

    def test_amount_mismatch_is_refused_and_alerted(self):
        order, _product = self._stranded()
        self._gateway(_payment_item(amount=999999))

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual(summary.unresolved, 1)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ("pending", "pending"))
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="healer:pay_HEAL1").outcome,
            PaymentEvent.Outcome.REFUSED,
        )
        self.assertEqual(len(mail.outbox), 1)

    def test_already_paid_order_is_not_a_candidate(self):
        paid = Order.objects.create(
            user=self.make_user("paid"),
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            status="confirmed",
            payment_status="captured",
            razorpay_order_id="order_PAID1",
        )
        PaymentEvent.objects.create(
            event_id="evt_PAID1",
            dedup_key="d" * 64,
            event_type="payment.captured",
            payload={},
            order=paid,
            gateway_payment_id="pay_PAID1",
            amount=Decimal("1200.50"),
            outcome=PaymentEvent.Outcome.REFUSED,
        )
        client = self._gateway(_payment_item(order_id="order_PAID1"))

        summary = heal_stranded_captures()

        self.assertEqual(summary.scanned, 0)
        self.assertEqual(client.order.payments.call_count, 0)
        self.assertEqual(PaymentEvent.objects.count(), 1)
        paid.refresh_from_db()
        self.assertEqual((paid.status, paid.payment_status), ("confirmed", "captured"))

    def test_cod_order_is_never_probed(self):
        Order.objects.create(
            user=self.make_user("cod"),
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            payment_method="cod",
            payment_status="cod_pending",
            razorpay_order_id="order_COD1",
        )
        client = self._gateway(_payment_item(order_id="order_COD1"))

        summary = heal_stranded_captures()

        self.assertEqual(summary.scanned, 0)
        self.assertEqual(client.order.payments.call_count, 0)


@tag("orders")
@override_settings(STRAND_HEAL_MIN_AGE_SECONDS=0)
class StrandHealerLocalEvidenceTests(WebhookTestCase):
    """Cheap evidence: an already-recorded or refused capture event."""

    def _order_with_item(self):
        order = self.make_pending_order(username="local")
        product = self.add_item(order, quantity=2)
        self.hold_for(order, product, quantity=2)
        return order, product

    def test_recorded_capture_event_is_replayed_once(self):
        order, product = self._order_with_item()
        body = self.capture_event(order, payment_id="pay_LOCAL1")
        event = _recorded_event(order, body)

        summary = heal_stranded_captures()

        self.assertEqual((summary.sold, summary.local_events), (1, 1))
        event.refresh_from_db()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)
        order.refresh_from_db()
        self.assertEqual(
            (order.status, order.payment_status), ("confirmed", "captured")
        )
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)

        again = heal_stranded_captures()
        self.assertEqual(again.sold, 0)
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)

    def test_refused_capture_that_can_bind_is_redriven_once(self):
        order, _product = self._order_with_item()
        body = self.capture_event(order, payment_id="pay_RETRY1")
        event = _recorded_event(
            order,
            body,
            event_id="evt_RETRY1",
            outcome=PaymentEvent.Outcome.REFUSED,
        )
        client = self.razorpay_mock(order_id=order.razorpay_order_id)
        client.payment.fetch.return_value = _payment_item(
            payment_id="pay_RETRY1", order_id=order.razorpay_order_id
        )

        summary = heal_stranded_captures()

        self.assertEqual(summary.sold, 1)
        event.refresh_from_db()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)
        order.refresh_from_db()
        self.assertEqual(
            (order.status, order.payment_status), ("confirmed", "captured")
        )
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)
        again = heal_stranded_captures()
        self.assertEqual(again.sold, 0)
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)

    def test_refused_capture_that_cannot_bind_alerts(self):
        order, _product = self._order_with_item()
        body = self.capture_event(order, payment_id="pay_REFUSED1")
        body["payload"]["payment"]["entity"]["status"] = "authorized"
        _recorded_event(
            order,
            body,
            event_id="evt_REFUSED1",
            outcome=PaymentEvent.Outcome.REFUSED,
        )

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual((summary.unresolved, summary.local_events), (1, 1))
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ("pending", "pending"))
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("pay_REFUSED1", mail.outbox[0].body)

    def test_two_local_evidence_orders_count_twice(self):
        for index in (1, 2):
            order = self.make_pending_order(
                username=f"local{index}", gateway_order=f"order_LOCAL{index}"
            )
            body = self.capture_event(order, payment_id=f"pay_LOCAL{index}")
            body["payload"]["payment"]["entity"]["status"] = "authorized"
            _recorded_event(
                order,
                body,
                event_id=f"evt_LOCAL{index}",
                outcome=PaymentEvent.Outcome.REFUSED,
            )

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual((summary.local_events, summary.unresolved), (2, 2))

    def test_applied_event_on_a_pending_order_is_unresolved(self):
        order, _product = self._order_with_item()
        self.razorpay_mock(order_id=order.razorpay_order_id)
        PaymentEvent.objects.create(
            event_id="evt_APPLIED1",
            dedup_key="a" * 64,
            event_type="payment.captured",
            payload={},
            order=order,
            gateway_payment_id="pay_APPLIED1",
            amount=Decimal("1200.50"),
            outcome=PaymentEvent.Outcome.APPLIED,
        )

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual(summary.unresolved, 1)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ("pending", "pending"))
        self.assertEqual(StockMovement.objects.count(), 0)

    @override_settings(STRAND_HEAL_MAX_AGE_SECONDS=60)
    def test_local_evidence_is_healed_past_the_probe_age_limit(self):
        order = self.make_pending_order(username="oldlocal")
        product = self.add_item(order, quantity=2)
        self.hold_for(order, product, quantity=2)
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        body = self.capture_event(order, payment_id="pay_OLDLOCAL")
        event = _recorded_event(order, body, event_id="evt_OLDLOCAL")
        client = self.razorpay_mock(order_id=order.razorpay_order_id)
        client.payment.fetch.return_value = _payment_item(
            payment_id="pay_OLDLOCAL", order_id=order.razorpay_order_id
        )

        summary = heal_stranded_captures()

        self.assertEqual(summary.sold, 1)
        event.refresh_from_db()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")

    def test_partial_refund_for_a_bound_payment_is_not_sold(self):
        order, _product = self._order_with_item()
        Order.objects.filter(pk=order.pk).update(razorpay_payment_id="pay_BOUND3")
        order.refresh_from_db()
        client = self.razorpay_mock(order_id=order.razorpay_order_id)
        item = _payment_item(payment_id="pay_BOUND3", order_id=order.razorpay_order_id)
        item.update(amount_refunded=30000, refund_status="partial")
        client.payment.fetch.return_value = item

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual((summary.sold, summary.unresolved), (0, 1))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_resolution_classifies_the_committed_shapes(self):
        order, _product = self._order_with_item()
        self.assertEqual(
            _resolution_for(
                order.pk,
                gateway_payment_id="pay_X",
                outcome=PaymentEvent.Outcome.RECORDED,
            ).kind,
            "deferred",
        )
        self.assertEqual(
            _resolution_for(
                order.pk,
                gateway_payment_id="pay_X",
                outcome=PaymentEvent.Outcome.APPLIED,
            ).kind,
            "unresolved",
        )
        self.assertEqual(
            _resolution_for(order.pk, gateway_payment_id="pay_X").kind,
            "unresolved",
        )
        refunded = Order.objects.create(
            user=self.make_user("refunded-classify"),
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            payment_status="refunded",
        )
        self.assertEqual(
            _resolution_for(refunded.pk, gateway_payment_id="pay_X").kind, "noop"
        )
        bound_elsewhere = Order.objects.create(
            user=self.make_user("bound-classify"),
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            status="confirmed",
            payment_status="captured",
            razorpay_payment_id="pay_OWNER",
        )
        self.assertEqual(
            _resolution_for(bound_elsewhere.pk, gateway_payment_id="pay_SECOND").kind,
            "unresolved",
        )

    def test_unconfigured_provider_leaves_a_bound_payment_alone(self):
        order, _product = self._order_with_item()
        Order.objects.filter(pk=order.pk).update(razorpay_payment_id="pay_BOUND2")
        order.refresh_from_db()

        with override_settings(RAZORPAY_KEY_SECRET=""):
            summary = heal_stranded_captures()

        self.assertEqual(summary.noop, 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def _bound_orders(self, count, *, prefix):
        gateway = {}
        for index in range(count):
            order = self.make_pending_order(
                username=f"{prefix.lower()}{index}",
                gateway_order=f"order_{prefix}{index}",
            )
            Order.objects.filter(pk=order.pk).update(
                razorpay_payment_id=f"pay_{prefix}{index}"
            )
            gateway[f"pay_{prefix}{index}"] = f"order_{prefix}{index}"
        return gateway

    @staticmethod
    def _authorized_fetch(gateway):
        def fetch(payment_id, timeout=None):
            return _payment_item(
                payment_id=payment_id,
                order_id=gateway[payment_id],
                status="authorized",
            )

        return fetch

    @override_settings(STRAND_HEAL_PROBE_BATCH=3)
    def test_probe_batch_bounds_local_evidence_provider_reads(self):
        gateway = self._bound_orders(6, prefix="BUDGET")
        client = self.razorpay_mock()
        client.payment.fetch.side_effect = self._authorized_fetch(gateway)

        summary = heal_stranded_captures()

        # Literal pin: three reads, not one per local-evidence candidate.
        self.assertEqual(client.payment.fetch.call_count, 3)
        self.assertEqual(summary.skipped, 1)

    @override_settings(STRAND_HEAL_PROBE_BATCH=2)
    def test_local_evidence_budget_exhaustion_resumes_at_the_cursor(self):
        gateway = self._bound_orders(4, prefix="RESUME")
        client = self.razorpay_mock()
        client.payment.fetch.side_effect = self._authorized_fetch(gateway)

        heal_stranded_captures()
        first = [call.args[0] for call in client.payment.fetch.call_args_list]
        heal_stranded_captures()
        second = [
            call.args[0] for call in client.payment.fetch.call_args_list[len(first) :]
        ]

        self.assertEqual(first, ["pay_RESUME0", "pay_RESUME1"])
        self.assertEqual(second, ["pay_RESUME2", "pay_RESUME3"])

    @override_settings(STRAND_HEAL_PROBE_BATCH=2)
    def test_local_reads_share_the_probe_budget(self):
        gateway = self._bound_orders(2, prefix="SHARE")
        self.make_pending_order(username="shared-probe", gateway_order="order_SHARE9")
        client = self.razorpay_mock()
        client.payment.fetch.side_effect = self._authorized_fetch(gateway)
        client.order.payments.return_value = _collection()

        heal_stranded_captures()

        self.assertEqual(client.payment.fetch.call_count, 2)
        self.assertEqual(client.order.payments.call_count, 0)

    @override_settings(STRAND_HEAL_PROBE_BATCH=1)
    def test_refused_redrive_reads_are_budgeted_and_resume_next_pass(self):
        gateway = {}
        for index in range(2):
            order = self.make_pending_order(
                username=f"redrive{index}", gateway_order=f"order_REDRIVE{index}"
            )
            product = self.add_item(order, quantity=2)
            self.hold_for(order, product, quantity=2)
            body = self.capture_event(order, payment_id=f"pay_REDRIVE{index}")
            _recorded_event(
                order,
                body,
                event_id=f"evt_REDRIVE{index}",
                outcome=PaymentEvent.Outcome.REFUSED,
            )
            gateway[f"pay_REDRIVE{index}"] = f"order_REDRIVE{index}"
        client = self.razorpay_mock()

        def fetch(payment_id, timeout=None):
            return _payment_item(payment_id=payment_id, order_id=gateway[payment_id])

        client.payment.fetch.side_effect = fetch

        first_pass = heal_stranded_captures()
        first = [call.args[0] for call in client.payment.fetch.call_args_list]
        second_pass = heal_stranded_captures()
        second = [
            call.args[0] for call in client.payment.fetch.call_args_list[len(first) :]
        ]

        self.assertEqual((first_pass.sold, first), (1, ["pay_REDRIVE0"]))
        # The blocked re-drive kept no cooldown marker, so it runs at once.
        self.assertEqual((second_pass.sold, second), (1, ["pay_REDRIVE1"]))

    def test_provider_cannot_find_the_bound_payment(self):
        order, _product = self._order_with_item()
        Order.objects.filter(pk=order.pk).update(razorpay_payment_id="pay_GONE1")
        order.refresh_from_db()
        client = self.razorpay_mock(order_id=order.razorpay_order_id)
        client.payment.fetch.side_effect = razorpay.errors.BadRequestError("gone")

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual(summary.unresolved, 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(len(mail.outbox), 1)

    def test_each_provider_read_failure_is_counted(self):
        for index in (1, 2):
            order = self.make_pending_order(
                username=f"down{index}", gateway_order=f"order_DOWN{index}"
            )
            Order.objects.filter(pk=order.pk).update(
                razorpay_payment_id=f"pay_DOWN{index}"
            )
        client = self.razorpay_mock()
        client.payment.fetch.side_effect = razorpay.errors.ServerError("down")

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual((summary.probe_failed, summary.unresolved), (2, 2))

    def test_provider_read_failure_for_the_bound_payment_is_loud(self):
        order, _product = self._order_with_item()
        Order.objects.filter(pk=order.pk).update(razorpay_payment_id="pay_DOWN1")
        order.refresh_from_db()
        client = self.razorpay_mock(order_id=order.razorpay_order_id)
        client.payment.fetch.side_effect = razorpay.errors.ServerError("down")

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual((summary.probe_failed, summary.unresolved), (1, 1))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(len(mail.outbox), 1)

    def test_bound_payment_id_is_confirmed_at_the_provider(self):
        order, product = self._order_with_item()
        Order.objects.filter(pk=order.pk).update(razorpay_payment_id="pay_BOUND1")
        order.refresh_from_db()
        client = self.razorpay_mock(order_id=order.razorpay_order_id)
        client.payment.fetch.return_value = _payment_item(
            payment_id="pay_BOUND1", order_id=order.razorpay_order_id
        )

        summary = heal_stranded_captures()

        self.assertEqual((summary.sold, summary.local_events), (1, 1))
        self.assertEqual(client.payment.fetch.call_args.args[0], "pay_BOUND1")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)


@tag("orders")
@override_settings(STRAND_HEAL_MIN_AGE_SECONDS=0)
class StrandHealerHeldTests(WebhookTestCase):
    """Unhealable sales must route to held-for-refund, exactly once."""

    def setUp(self):
        super().setUp()
        # The lifecycle registry is process-global and other suites clear it;
        # this test asserts the production hook wiring, so make it present.
        from orders.held_auto_refund import register

        register()

    def _capture_enqueue(self):
        from orders.tasks import issue_held_capture_refund

        self.enqueued = []
        return patch.object(
            issue_held_capture_refund,
            "delay",
            side_effect=lambda *args: self.enqueued.append(args),
        )

    def _stranded_stockout(self):
        order = self.make_pending_order(username="held")
        product = self.add_item(order, quantity=2)
        self.hold_for(order, product, quantity=2)
        Product.objects.filter(pk=product.pk).update(stock=0)
        product.variants.update(stock=0)
        client = self.razorpay_mock()
        client.order.payments.return_value = _collection(
            _payment_item(order_id=order.razorpay_order_id)
        )
        return order

    def test_stockout_capture_is_held_and_refund_intent_reserved_once(self):
        order = self._stranded_stockout()
        with self._capture_enqueue():
            with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
                with self.captureOnCommitCallbacks(execute=True):
                    summary = heal_stranded_captures()
                second = heal_stranded_captures()

        self.assertEqual((summary.held, second.held), (1, 0))
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNotNone(order.held_for_refund_at)
        self.assertEqual(
            Refund.objects.filter(
                order=order,
                idempotency_key=f"held-capture-{order.pk}-pay_HEAL1",
            ).count(),
            1,
        )
        self.assertEqual(StockMovement.objects.count(), 0)
        held_audits = AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_STOCK_CONFLICT
        )
        self.assertEqual(held_audits.count(), 1)
        self.assertEqual(held_audits.get().detail["settlement"], "held_for_refund")

    def test_cancelled_order_capture_is_held_exactly_once(self):
        # Cancelled: the transition gate refuses the sale, the held bind is
        # the only legal disposition (guard-held-capture exemption).
        order = self.make_pending_order(username="cancelled")
        product = self.add_item(order, quantity=2)
        self.hold_for(order, product, quantity=2)
        order.status = "cancelled"
        order.save(update_fields=["status"])
        client = self.razorpay_mock()
        client.order.payments.return_value = _collection(
            _payment_item(order_id=order.razorpay_order_id)
        )

        with self._capture_enqueue():
            with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=False):
                summary = heal_stranded_captures()
                second = heal_stranded_captures()

        self.assertEqual((summary.held, second.held), (1, 0))
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNotNone(order.held_for_refund_at)
        self.assertEqual(Refund.objects.count(), 0)  # flag off: loud audit only
        held_audits = AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
            order=order,
        )
        self.assertEqual(held_audits.count(), 1)
        self.assertEqual(
            held_audits.get().detail["reason"], "capture_transition_refused"
        )
        product.refresh_from_db()
        self.assertEqual(product.sellable_stock(), 10)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_replayed_cancelled_capture_alerts_with_the_order(self):
        order = self.make_pending_order(username="replayed")
        order.status = "cancelled"
        order.save(update_fields=["status"])
        body = self.capture_event(order, payment_id="pay_REPLAY1")
        _recorded_event(order, body, event_id="evt_REPLAY1")

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual(summary.held, 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNotNone(order.held_for_refund_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(f"order {order.pk}", mail.outbox[0].subject)

    def test_refused_cancelled_capture_is_redriven_into_held(self):
        # The webhook's maintenance refusal is terminal and binds nothing;
        # the healer re-drives it after reopening through the same handler.
        order = self.make_pending_order(username="maint")
        order.status = "cancelled"
        order.save(update_fields=["status"])
        body = self.capture_event(order, payment_id="pay_MAINT1")
        _recorded_event(
            order,
            body,
            event_id="evt_MAINT1",
            outcome=PaymentEvent.Outcome.REFUSED,
        )
        client = self.razorpay_mock(order_id=order.razorpay_order_id)
        client.payment.fetch.return_value = _payment_item(
            payment_id="pay_MAINT1", order_id=order.razorpay_order_id
        )

        summary = heal_stranded_captures()

        self.assertEqual(summary.held, 1)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_MAINT1")
        self.assertIsNotNone(order.held_for_refund_at)
        audits = AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
            order=order,
        )
        self.assertEqual(audits.count(), 1)
        self.assertEqual(audits.get().detail["settlement"], "held_for_refund")
        self.assertEqual(heal_stranded_captures().held, 0)

    def test_refused_capture_already_refunded_at_gateway_is_not_rebound(self):
        order = self.make_pending_order(username="maint-refunded")
        order.status = "cancelled"
        order.save(update_fields=["status"])
        body = self.capture_event(order, payment_id="pay_MAINT2")
        _recorded_event(
            order,
            body,
            event_id="evt_MAINT2",
            outcome=PaymentEvent.Outcome.REFUSED,
        )
        client = self.razorpay_mock(order_id=order.razorpay_order_id)
        item = _payment_item(payment_id="pay_MAINT2", order_id=order.razorpay_order_id)
        item.update(amount_refunded=120050, refund_status="full")
        client.payment.fetch.return_value = item

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual(summary.held, 0)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.held_for_refund_at)
        self.assertEqual(Refund.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 1)

    def test_accounted_partial_refund_binds_held_and_books_the_refund(self):
        order = self.make_pending_order(username="maint-partial")
        order.status = "cancelled"
        order.save(update_fields=["status"])
        body = self.capture_event(order, payment_id="pay_PARTIAL1")
        _recorded_event(
            order,
            body,
            event_id="evt_PARTIAL1",
            outcome=PaymentEvent.Outcome.REFUSED,
        )
        client = self.razorpay_mock(order_id=order.razorpay_order_id)
        item = _payment_item(
            payment_id="pay_PARTIAL1", order_id=order.razorpay_order_id
        )
        item.update(amount_refunded=20000, refund_status="partial")
        client.payment.fetch.return_value = item
        # The refund webhook arrived before the payment could be bound, so it
        # is recorded bare; the held bind is what books it.
        # Two deliveries, so the sum (not just the last amount) is what
        # has to match the gateway's 20000.
        for index, amount_minor in ((1, 5000), (2, 15000)):
            refund_body = {
                "entity": "event",
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "entity": "refund",
                            "id": f"rfnd_PARTIAL{index}",
                            "payment_id": "pay_PARTIAL1",
                            "amount": amount_minor,
                            "currency": "INR",
                        }
                    }
                },
            }
            PaymentEvent.objects.create(
                event_id=f"evt_RFND_REC{index}",
                dedup_key=str(index) * 64,
                event_type="payment.refunded",
                payload=_minimised_payload(refund_body),
                gateway_payment_id="pay_PARTIAL1",
                amount=Decimal("200.00") / 4 * index,
                outcome=PaymentEvent.Outcome.RECORDED,
            )

        summary = heal_stranded_captures()

        self.assertEqual(summary.held, 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.razorpay_payment_id, "pay_PARTIAL1")
        self.assertIsNotNone(order.held_for_refund_at)
        booked = Refund.objects.filter(order=order, status=Refund.Status.PROCESSED)
        self.assertEqual(booked.count(), 2)
        self.assertEqual(sum(row.amount for row in booked), Decimal("200.00"))
        self.assertEqual(order.refundable_remaining, Decimal("1000.50"))

    def _refused_partial_capture(self, username, payment_id):
        order = self.make_pending_order(username=username)
        order.status = "cancelled"
        order.save(update_fields=["status"])
        body = self.capture_event(order, payment_id=payment_id)
        _recorded_event(
            order,
            body,
            event_id=f"evt_CAP_{username}",
            outcome=PaymentEvent.Outcome.REFUSED,
        )
        client = self.razorpay_mock(order_id=order.razorpay_order_id)
        item = _payment_item(payment_id=payment_id, order_id=order.razorpay_order_id)
        item.update(amount_refunded=20000, refund_status="partial")
        client.payment.fetch.return_value = item
        return order

    def _record_refund(self, payment_id, refund_id, amount, event_id, event_type):
        body = {
            "entity": "event",
            "event": event_type,
            "payload": {
                "refund": {
                    "entity": {
                        "entity": "refund",
                        "id": refund_id,
                        "payment_id": payment_id,
                        "amount": amount,
                        "currency": "INR",
                    }
                }
            },
        }
        return PaymentEvent.objects.create(
            event_id=event_id,
            dedup_key=event_id.ljust(64, "x"),
            event_type=event_type,
            payload=_minimised_payload(body),
            gateway_payment_id=payment_id,
            amount=Decimal("200.00"),
            outcome=PaymentEvent.Outcome.RECORDED,
        )

    def test_repeat_and_amountless_refund_notices_still_account(self):
        order = self._refused_partial_capture("dup-notices", "pay_DUP1")
        # One gateway refund, reported by both spellings, one notice without
        # an amount: it is still one bookable 200.00 refund.
        self._record_refund(
            "pay_DUP1", "rfnd_DUP1", None, "evt_DUP_A", "payment.refunded"
        )
        self._record_refund(
            "pay_DUP1", "rfnd_DUP1", 20000, "evt_DUP_B", "refund.processed"
        )
        self._record_refund(
            "pay_DUP1", "rfnd_DUP1", 20000, "evt_DUP_C", "payment.refunded"
        )

        summary = heal_stranded_captures()

        self.assertEqual(summary.held, 1)
        order.refresh_from_db()
        self.assertEqual(order.razorpay_payment_id, "pay_DUP1")
        self.assertIsNotNone(order.held_for_refund_at)
        self.assertEqual(Refund.objects.filter(order=order).count(), 1)
        self.assertEqual(order.refundable_remaining, Decimal("1000.50"))

    def test_refund_delivery_without_an_id_is_not_accountable(self):
        order = self._refused_partial_capture("no-id", "pay_NOID1")
        body = {
            "entity": "event",
            "event": "payment.refunded",
            "payload": {
                "refund": {
                    "entity": {
                        "entity": "refund",
                        "payment_id": "pay_NOID1",
                        "amount": 20000,
                        "currency": "INR",
                    }
                }
            },
        }
        PaymentEvent.objects.create(
            event_id="evt_NOID_A",
            dedup_key="n" * 64,
            event_type="payment.refunded",
            payload=_minimised_payload(body),
            gateway_payment_id="pay_NOID1",
            amount=Decimal("200.00"),
            outcome=PaymentEvent.Outcome.RECORDED,
        )

        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            summary = heal_stranded_captures()

        self.assertEqual(summary.held, 0)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertEqual(Refund.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 1)

    def test_flag_off_held_capture_still_alerts(self):
        self._stranded_stockout()
        with override_settings(ALERT_RECIPIENTS="staff@x.com"):
            with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=False):
                heal_stranded_captures()

        self.assertEqual(Refund.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("held", mail.outbox[0].subject.lower())


@tag("orders")
class StrandHealerUnitPins(SimpleTestCase):
    # The money-budget decorator sets the session before the task body.
    databases = {"default"}

    def test_as_dict_drops_zero_counts(self):
        self.assertEqual(HealSummary(sold=1).as_dict(), {"sold": 1})
        self.assertEqual(HealSummary().as_dict(), {})

    def test_event_id_is_column_bounded_and_deterministic(self):
        long_payment = "pay_" + "x" * 140
        first = _healer_event_id(long_payment)
        self.assertEqual(first, _healer_event_id(long_payment))
        self.assertLessEqual(len(first), 100)
        self.assertTrue(first.startswith("healer:"))
        self.assertNotEqual(first, _healer_event_id(long_payment + "y"))
        self.assertEqual(_healer_event_id("pay_SHORT"), "healer:pay_SHORT")

    def test_command_prints_the_pass_metrics(self):
        with patch.object(
            heal_command,
            "heal_stranded_captures",
            return_value=HealSummary(sold=2, held=1),
        ):
            out = StringIO()
            call_command("heal_stranded_captures", stdout=out)
        self.assertEqual(out.getvalue().strip(), "heal_stranded_captures sold=2 held=1")

    def test_beat_task_runs_the_command(self):
        with patch.object(orders_tasks, "call_command") as called:
            orders_tasks.heal_stranded_captures()
        called.assert_called_once_with("heal_stranded_captures", verbosity=0)


@tag("orders")
@override_settings(STRAND_HEAL_MIN_AGE_SECONDS=0)
class StrandHealerWiringTests(SimpleTestCase):
    def test_task_name_and_beat_entry_are_pinned(self):
        self.assertEqual(heal_task.name, "orders.tasks.heal_stranded_captures")
        entry = dj_settings.CELERY_BEAT_EXTRA_SCHEDULE["heal_stranded_captures"]
        self.assertEqual(entry["task"], "orders.tasks.heal_stranded_captures")
        self.assertEqual(entry["schedule"].run_every.total_seconds(), 60)


@tag("orders")
@override_settings(
    STRAND_HEAL_MIN_AGE_SECONDS=0,
    STRAND_HEAL_PROBE_COOLDOWN_SECONDS=0,
    RAZORPAY_KEY_ID="rzp_test_CONCURRENCY",
    RAZORPAY_KEY_SECRET="concurrency-secret",
)
class StrandHealerConcurrencyTests(TransactionTestCase):
    """Two real connections race the same capture; exactly one may win."""

    reset_sequences = True

    def setUp(self):
        cache.clear()
        self.buyer = User.objects.create_user(
            username="race-buyer", password="S3cure-Passphrase!"
        )
        self.product = Product.objects.create(
            name="Race Cartwright",
            description="",
            price=Decimal("499.99"),
            size=50,
            stock=10,
            category="Floral",
        )
        self.order = Order.objects.create(
            user=self.buyer,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            razorpay_order_id="order_RACEHEAL",
        )
        self.order.order_number = f"ORD-2026-{self.order.pk:08d}"
        self.order.save(update_fields=["order_number"])
        OrderItem.objects.create(
            order=self.order,
            product=self.product,
            product_name=self.product.name,
            price=self.product.price,
            quantity=2,
            subtotal=self.product.price * 2,
        )
        self.hold = StockReservation.objects.create(
            product=self.product,
            order=self.order,
            owner=self.buyer,
            quantity=2,
            status=StockReservation.Status.ACTIVE,
            expires_at=timezone.now() + timedelta(hours=1),
        )

    def _run_pair(self):
        barrier = threading.Barrier(2)
        results, errors = {}, {}

        def side_effect(*_args, **_kwargs):
            # Both threads hold a gateway answer before either may write.
            barrier.wait(timeout=15)
            return _collection(_payment_item(order_id="order_RACEHEAL"))

        patcher = patch.object(razorpay, "Client")
        client_cls = patcher.start()
        self.addCleanup(patcher.stop)
        client = client_cls.return_value
        client.order.payments.side_effect = side_effect

        def run(name):
            try:
                barrier.wait(timeout=15)
                results[name] = heal_stranded_captures()
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors[name] = exc
            finally:
                connection.close()

        threads = [
            threading.Thread(target=run, args=("first",)),
            threading.Thread(target=run, args=("second",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        return threads, results, errors

    def test_concurrent_healer_runs_commit_exactly_one_sale(self):
        if connection.vendor != "postgresql":
            self.skipTest(
                "two-connection row-lock race; only PostgreSQL locks make "
                "the exactly-once property real"
            )
        threads, results, errors = self._run_pair()

        for thread in threads:
            self.assertFalse(thread.is_alive(), "healer thread hung")
        self.assertEqual(errors, {})
        self.assertEqual(len(results), 2)
        self.assertEqual(
            sum(summary.sold for summary in results.values()),
            1,
            results,
        )
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "confirmed")
        self.assertEqual(self.order.payment_status, "captured")
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 8)
        self.assertEqual(StockMovement.objects.filter(order=self.order).count(), 1)

    def test_concurrent_healer_runs_bind_held_exactly_once(self):
        if connection.vendor != "postgresql":
            self.skipTest(
                "two-connection row-lock race; only PostgreSQL locks make "
                "the exactly-once property real"
            )
        self.order.status = "cancelled"
        self.order.save(update_fields=["status"])
        threads, results, errors = self._run_pair()

        for thread in threads:
            self.assertFalse(thread.is_alive(), "healer thread hung")
        self.assertEqual(errors, {})
        self.assertEqual(sum(summary.held for summary in results.values()), 1, results)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "cancelled")
        self.assertEqual(self.order.payment_status, "captured")
        self.assertIsNotNone(self.order.held_for_refund_at)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertEqual(Refund.objects.count(), 0)
