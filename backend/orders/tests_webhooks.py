import hashlib
import hmac
import json
import threading
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import razorpay
from celery.beat import Scheduler
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.models.query import QuerySet
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework.permissions import AllowAny

from common import notifications
from common.models import AuditEvent, NotificationOutbox
from common.testing import ApiTestCase
from orders.inventory import (
    CouponUsageExceeded,
    StockUnavailable,
    commit_order_sale,
)
from orders.models import (
    Coupon,
    Order,
    OrderItem,
    OrderStatusEvent,
    PaymentEvent,
    Refund,
)
from orders.state import (
    CAPTURED_MONEY_PAYMENT_STATUSES,
    CAPTURED_SALE_PAYMENT_STATUSES,
    TRIGGER_PAYMENT_WEBHOOK,
    status_for_payment,
)
from orders.views import payment as payment_views
from orders.webhooks import (
    _apply_captured,
    _apply_refunded,
    _dedup_key,
    _minimised_payload,
    razorpay_webhook,
    replay_recorded_event,
)
from products.models import Product, StockMovement, StockReservation

WEBHOOK_URL = "/api/v1/webhooks/razorpay/"
WEBHOOK_SECRET = "TESTINGONLY-WEBHOOK-SECRET-DO-NOT-USE"


@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class WebhookTestCase(ApiTestCase):
    def sign(self, raw_body):
        return hmac.new(
            WEBHOOK_SECRET.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()

    def deliver(self, body, event_id="evt_TEST0001", signature=None, raw=None):
        payload = raw if raw is not None else json.dumps(body).encode("utf-8")
        headers = {}
        if event_id is not None:
            headers["HTTP_X_RAZORPAY_EVENT_ID"] = event_id
        headers["HTTP_X_RAZORPAY_SIGNATURE"] = (
            self.sign(payload) if signature is None else signature
        )
        return self.client.post(
            WEBHOOK_URL,
            data=payload,
            content_type="application/json",
            **headers,
        )

    def make_pending_order(
        self,
        total="1200.50",
        gateway_order="order_TEST9",
        gateway_payment=None,
        username="buyer",
    ):
        user = self.make_user(username=username)
        order = Order.objects.create(
            user=user,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal(total),
        )
        # Direct ORM skips create_order's mint; customers see
        # order_number, never the pk (PR #148).
        order.order_number = f"ORD-2026-{order.pk:08d}"
        order.razorpay_order_id = gateway_order
        order.razorpay_payment_id = gateway_payment
        order.save(
            update_fields=[
                "order_number",
                "razorpay_order_id",
                "razorpay_payment_id",
            ]
        )
        return order

    def capture_event(
        self,
        order,
        payment_id="pay_TEST9",
        amount_minor=120050,
        event="payment.captured",
        status="captured",
    ):
        return {
            "entity": "event",
            "account_id": "acc_TEST",
            "event": event,
            "contains": ["payment"],
            "payload": {
                "payment": {
                    "entity": {
                        "entity": "payment",
                        "id": payment_id,
                        "amount": amount_minor,
                        "currency": "INR",
                        "order_id": order.razorpay_order_id,
                        "captured": status == "captured",
                        "status": status,
                    }
                }
            },
        }

    def capture_event_both_readers(
        self,
        order,
        payment_id="pay_TEST9",
        amount_minor=120050,
        currency="INR",
    ):
        """A capture body both the pre-fix and the fixed reader can bind.

        The pre-fix reader takes ``payload.payment`` as the payment; the fixed
        reader takes ``payload.payment.entity``. Mirror the entity's fields one
        level up so the currency decision, not the envelope fix, is what each
        side observes.
        """
        body = self.capture_event(
            order, payment_id=payment_id, amount_minor=amount_minor
        )
        entity = body["payload"]["payment"]["entity"]
        entity["currency"] = currency
        body["payload"]["payment"]["currency"] = currency
        body["payload"]["payment"].update(
            {
                "id": entity["id"],
                "amount": entity["amount"],
                "order_id": entity["order_id"],
            }
        )
        return body

    def hold_stock(self, order, quantity=1, status=StockReservation.Status.ACTIVE):
        return StockReservation.objects.create(
            product=self.make_product(stock=10),
            order=order,
            owner=order.user,
            quantity=quantity,
            status=status,
            expires_at=timezone.now() + timedelta(hours=1),
        )

    def add_item(self, order, product=None, quantity=2):
        product = self.make_product(stock=10) if product is None else product
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=product.price,
            quantity=quantity,
            subtotal=product.price * quantity,
        )
        return product

    def hold_for(self, order, product, quantity=2):
        return StockReservation.objects.create(
            product=product,
            order=order,
            owner=order.user,
            quantity=quantity,
            status=StockReservation.Status.ACTIVE,
            expires_at=timezone.now() + timedelta(hours=1),
        )

    def attach_coupon(self, order, coupon):
        order.coupon = coupon
        order.save(update_fields=["coupon"])
        return order

    def _verify(self, order):
        return self.client.post(
            "/api/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": order.razorpay_order_id,
                "razorpay_payment_id": "pay_TEST9",
                "razorpay_signature": "sig",
            },
            format="json",
        )


class SignatureVerificationTests(WebhookTestCase):
    def test_valid_signature_reconciles_the_captured_payment(self):
        order = self.make_pending_order()

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.fulfilment_status, "unfulfilled")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertIsNotNone(order.paid_at)
        event = PaymentEvent.objects.get(event_id="evt_TEST0001")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)
        self.assertEqual(event.order, order)
        self.assertEqual(event.amount, Decimal("1200.50"))
        self.assertEqual(str(event), "payment.captured evt_TEST0001 (applied)")

    def test_zero_decimal_capture_uses_the_currency_minor_unit(self):
        order = self.make_pending_order(total="1000.00")
        Order.objects.filter(pk=order.pk).update(currency="JPY")
        order.refresh_from_db()
        body = self.capture_event(order, amount_minor=1000)
        body["payload"]["payment"]["entity"]["currency"] = "JPY"

        response = self.deliver(body)

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        event = PaymentEvent.objects.get(event_id="evt_TEST0001")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)
        self.assertEqual(event.amount, Decimal("1000.00"))
        self.assertEqual(order.razorpay_order_minor_units, 1000)

    def test_fractional_zero_decimal_total_cannot_be_captured(self):
        order = self.make_pending_order(total="1000.49")
        Order.objects.filter(pk=order.pk).update(currency="JPY")
        order.refresh_from_db()
        body = self.capture_event(order, amount_minor=1000)
        body["payload"]["payment"]["entity"]["currency"] = "JPY"

        response = self.deliver(body)

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        event = PaymentEvent.objects.get(event_id="evt_TEST0001")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        self.assertEqual(event.amount, Decimal("1000.00"))

    def test_three_decimal_capture_uses_the_currency_minor_unit(self):
        order = self.make_pending_order(total="1.00")
        Order.objects.filter(pk=order.pk).update(currency="KWD")
        order.refresh_from_db()
        body = self.capture_event(order, amount_minor=1000)
        body["payload"]["payment"]["entity"]["currency"] = "KWD"

        response = self.deliver(body)

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        event = PaymentEvent.objects.get(event_id="evt_TEST0001")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)
        self.assertEqual(event.amount, Decimal("1.00"))

    def test_three_decimal_capture_with_inexact_minor_units_is_refused(self):
        order = self.make_pending_order(total="1.02")
        Order.objects.filter(pk=order.pk).update(currency="KWD")
        order.refresh_from_db()
        body = self.capture_event(order, amount_minor=1015)
        body["payload"]["payment"]["entity"]["currency"] = "KWD"

        response = self.deliver(body)

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        event = PaymentEvent.objects.get(event_id="evt_TEST0001")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        # 1015 fils is 1.015: not representable in the 2-dp column, so the
        # forensic amount is refused rather than recorded as 1.02.
        self.assertIsNone(event.amount)

    def test_store_money_refuses_only_amounts_the_column_cannot_hold(self):
        from orders.webhooks import _store_money

        self.assertIsNone(_store_money(1015, "KWD"))
        self.assertIsNone(_store_money(1, "KWD"))
        self.assertEqual(_store_money(1020, "KWD"), Decimal("1.02"))
        self.assertEqual(_store_money(1000, "JPY"), Decimal("1000.00"))
        self.assertEqual(_store_money(1000, "INR"), Decimal("10.00"))

    def test_three_decimal_capture_accepts_exact_minor_units(self):
        order = self.make_pending_order(total="1.02")
        Order.objects.filter(pk=order.pk).update(currency="KWD")
        order.refresh_from_db()
        body = self.capture_event(order, amount_minor=1020)
        body["payload"]["payment"]["entity"]["currency"] = "KWD"

        response = self.deliver(body)

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        event = PaymentEvent.objects.get(event_id="evt_TEST0001")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)
        self.assertEqual(event.amount, Decimal("1.02"))

    def test_invalid_signature_is_refused_and_moves_no_money(self):
        order = self.make_pending_order()

        response = self.deliver(self.capture_event(order), signature="deadbeef")

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.paid_at)
        self.assertFalse(PaymentEvent.objects.exists())

    def test_missing_signature_header_is_refused(self):
        order = self.make_pending_order()

        response = self.deliver(self.capture_event(order), signature="")

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertFalse(PaymentEvent.objects.exists())

    def test_signature_over_different_bytes_is_refused(self):
        # The signature covers the raw body, so a payload edited after signing (or a signature
        # copied from another delivery) does not verify.
        order = self.make_pending_order()
        body = self.capture_event(order)
        signature = self.sign(json.dumps(body).encode("utf-8"))
        body["payload"]["payment"]["entity"]["amount"] = 1

        response = self.deliver(body, signature=signature)

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def test_unsigned_forged_payload_cannot_mark_an_order_paid(self):
        order = self.make_pending_order()

        response = self.client.post(
            WEBHOOK_URL,
            data=json.dumps(self.capture_event(order)).encode("utf-8"),
            content_type="application/json",
            HTTP_X_RAZORPAY_EVENT_ID="evt_FORGED",
        )

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertFalse(OrderStatusEvent.objects.exists())

    @override_settings(RAZORPAY_WEBHOOK_SECRET="")
    def test_unconfigured_secret_fails_closed(self):
        order = self.make_pending_order()

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 503)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertFalse(PaymentEvent.objects.exists())

    def test_delivery_without_an_event_id_is_refused(self):
        order = self.make_pending_order()

        response = self.deliver(self.capture_event(order), event_id=None)

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertFalse(PaymentEvent.objects.exists())

    def test_non_ascii_signature_header_is_refused_not_crashed(self):
        # compare_digest raises TypeError on a non-ASCII str, so comparing the header verbatim would
        # let an anonymous caller force a 500 on a money endpoint (and a 500 makes the provider retry).
        order = self.make_pending_order()

        response = self.deliver(self.capture_event(order), signature="é" * 64)

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertFalse(PaymentEvent.objects.exists())

    def test_signature_with_surrounding_whitespace_is_refused(self):
        # The provider signs and compares a hex digest literally; a value with a trailing newline is
        # not what it sent.
        order = self.make_pending_order()
        payload = json.dumps(self.capture_event(order)).encode("utf-8")

        response = self.deliver(
            self.capture_event(order),
            signature=self.sign(payload) + "\n",
        )

        self.assertEqual(response.status_code, 400)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def test_signature_of_the_wrong_length_is_refused(self):
        order = self.make_pending_order()

        response = self.deliver(self.capture_event(order), signature="ab")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(PaymentEvent.objects.exists())


class SignatureRejectionAuditTests(WebhookTestCase):
    """AUD-026: unsigned or invalid deliveries leave one redacted durable row."""

    def rejection_events(self):
        return AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_SIGNATURE_REJECTED
        )

    def assert_one_rejection(self):
        self.assertEqual(self.rejection_events().count(), 1)
        return self.rejection_events().get()

    def test_unsigned_delivery_is_refused_and_writes_one_redacted_row(self):
        order = self.make_pending_order()
        payload = json.dumps(self.capture_event(order)).encode("utf-8")
        expected_body = {
            "error": "Invalid webhook signature",
            "code": "validation_error",
            "details": {},
        }

        response = self.client.post(
            WEBHOOK_URL,
            data=payload,
            content_type="application/json",
            HTTP_X_RAZORPAY_EVENT_ID="evt_REJECT01",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, expected_body)
        self.assertEqual(json.loads(response.content), expected_body)
        event = self.assert_one_rejection()
        self.assertEqual(event.category, AuditEvent.Category.PAYMENT)
        self.assertEqual(
            event.detail,
            {
                "reason": "signature_missing_or_invalid",
                "event_id": "evt_REJECT01",
            },
        )
        self.assertIsNone(event.actor)
        self.assertIsNone(event.order)

    def test_replayed_unsigned_delivery_writes_one_row_and_every_answer_is_400(self):
        order = self.make_pending_order()
        body = self.capture_event(order)

        responses = [
            self.deliver(body, event_id="evt_REPLAY01", signature="deadbeef")
            for _ in range(3)
        ]

        self.assertEqual(
            [response.status_code for response in responses], [400, 400, 400]
        )
        self.assertEqual(
            len({json.dumps(response.data) for response in responses}),
            1,
        )
        self.assertEqual(self.assert_one_rejection().detail["event_id"], "evt_REPLAY01")

    def test_an_audit_sink_failure_cannot_change_the_400(self):
        order = self.make_pending_order()

        with patch.object(
            AuditEvent, "record", side_effect=RuntimeError("audit sink is down")
        ) as record:
            with self.assertLogs("orders.webhooks", level="ERROR") as logs:
                response = self.deliver(
                    self.capture_event(order),
                    event_id="evt_SINKDOWN",
                    signature="deadbeef",
                )

        record.assert_called_once()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.rejection_events().count(), 0)
        self.assertNotIn("deadbeef", "\n".join(logs.output))
        self.assertNotIn(WEBHOOK_SECRET, "\n".join(logs.output))

    def test_the_row_payload_carries_no_body_secret_signature_or_pii(self):
        order = self.make_pending_order()
        body = self.capture_event(order)
        body["payload"]["payment"]["entity"]["notes"] = {
            "email": "buyer@example.com",
            "phone": "9876543210",
            "address": "12 Rose Lane",
            "marker": "SENTINEL-RAW-BODY-CONTENT",
        }
        signature = "deadbeef" * 8

        response = self.deliver(body, event_id="evt_PRIVATE01", signature=signature)

        self.assertEqual(response.status_code, 400)
        event = self.assert_one_rejection()
        self.assertEqual(set(event.detail), {"reason", "event_id"})
        serialized = json.dumps(event.detail)
        for forbidden in (
            signature,
            WEBHOOK_SECRET,
            "SENTINEL-RAW-BODY-CONTENT",
            "buyer@example.com",
            "9876543210",
            "12 Rose Lane",
        ):
            self.assertNotIn(forbidden, serialized)

    def test_the_delivery_id_is_stripped_and_bounded_before_it_reaches_the_row(self):
        order = self.make_pending_order()
        event_id = "  evt_" + "A" * 200 + "  "

        response = self.deliver(
            self.capture_event(order), event_id=event_id, signature="deadbeef"
        )

        self.assertEqual(response.status_code, 400)
        stored = self.assert_one_rejection().detail["event_id"]
        self.assertEqual(stored, "evt_" + "A" * 60)
        self.assertEqual(len(stored), 64)


class ReplayProtectionTests(WebhookTestCase):
    def test_replayed_event_id_has_no_second_effect(self):
        order = self.make_pending_order()
        body = self.capture_event(order)

        first = self.deliver(body)
        second = self.deliver(body)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(PaymentEvent.objects.count(), 1)
        self.assertEqual(OrderStatusEvent.objects.count(), 1)
        self.assertEqual(
            OrderStatusEvent.objects.get().trigger,
            TRIGGER_PAYMENT_WEBHOOK,
        )
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_PAID
            ).count(),
            1,
        )
        # One customer notification, not two: the outbox dedup_key collapses the second delivery's
        # enqueue, and nothing is sent on the delivery thread.
        self.assertEqual(
            NotificationOutbox.objects.filter(
                event_type=AuditEvent.EventType.ORDER_PAID
            ).count(),
            1,
        )
        self.assertEqual(len(mail.outbox), 0)
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")

    def test_replay_converts_no_further_stock_holds(self):
        order = self.make_pending_order()
        hold = self.hold_stock(order, quantity=2)
        body = self.capture_event(order)

        self.deliver(body)
        self.deliver(body)

        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.CONVERTED)
        self.assertEqual(
            StockReservation.objects.filter(
                order=order,
                status=StockReservation.Status.CONVERTED,
            ).count(),
            1,
        )

    def test_same_signed_body_with_a_fresh_event_id_is_recorded_once(self):
        # #113 inverts the old pin asserting a 2nd REFUSED row: the event-id
        # header is unsigned, so dedup derives from the signed payload.
        order = self.make_pending_order()
        first = self.deliver(self.capture_event(order), event_id="evt_TEST0001")
        order.refresh_from_db()
        paid_at = order.paid_at

        response = self.deliver(self.capture_event(order), event_id="evt_TEST0002")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "duplicate")
        order.refresh_from_db()
        self.assertEqual(order.paid_at, paid_at)
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(OrderStatusEvent.objects.count(), 1)
        self.assertEqual(PaymentEvent.objects.count(), 1)
        self.assertFalse(PaymentEvent.objects.filter(event_id="evt_TEST0002").exists())

    def test_stored_payload_drops_secret_and_pii_fields_and_is_bounded(self):
        order = self.make_pending_order()
        body = self.capture_event(order)
        entity = body["payload"]["payment"]["entity"]
        entity["notes"] = {
            "email": "buyer@example.com",
            "phone": "9876543210",
            "address": "12 Rose Lane",
            "marker": "SENTINEL-NOTES",
        }
        entity["email"] = "buyer@example.com"
        entity["contact"] = "+91-9876543210"
        entity["signature"] = "SENTINEL-SIGNATURE"
        entity["secret"] = "SENTINEL-SECRET"
        entity["card_number"] = "SENTINEL-CARD"
        entity["blob"] = "X" * 50000

        response = self.deliver(body, event_id="evt_REDACT01")

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get(event_id="evt_REDACT01")
        serialized = json.dumps(event.payload)
        for forbidden in (
            "SENTINEL-NOTES",
            "SENTINEL-SIGNATURE",
            "SENTINEL-SECRET",
            "SENTINEL-CARD",
            "buyer@example.com",
            "9876543210",
            "12 Rose Lane",
            "X" * 1000,
        ):
            self.assertNotIn(forbidden, serialized)
        from orders import webhooks as webhook_module

        bound = getattr(webhook_module, "PAYMENT_EVENT_PAYLOAD_MAX_BYTES", 8192)
        self.assertLessEqual(len(serialized.encode("utf-8")), bound)
        # Fields the replay/reconciliation handlers need survive minimisation.
        stored_entity = event.payload["payload"]["payment"]["entity"]
        self.assertEqual(stored_entity["id"], "pay_TEST9")
        self.assertEqual(stored_entity["order_id"], "order_TEST9")
        self.assertEqual(stored_entity["amount"], 120050)
        self.assertEqual(stored_entity["currency"], "INR")

    def test_stored_payload_drops_nested_contact_fields_under_entity(self):
        # #147: PII nested under the whitelisted "entity" key (dicts and lists
        # inside them) must not reach storage either.
        order = self.make_pending_order()
        body = self.capture_event(order)
        entity = body["payload"]["payment"]["entity"]
        entity["entity"] = {
            "email": "nested-buyer@example.com",
            "phone": "9000000001",
            "note": "NESTED-SECRET-NOTE",
            "items": [{"email": "list-buyer@example.com"}],
        }

        response = self.deliver(body, event_id="evt_NESTED01")

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get(event_id="evt_NESTED01")
        serialized = json.dumps(event.payload)
        for forbidden in (
            "nested-buyer@example.com",
            "9000000001",
            "NESTED-SECRET-NOTE",
            "list-buyer@example.com",
        ):
            self.assertNotIn(forbidden, serialized)
        stored_entity = event.payload["payload"]["payment"]["entity"]
        self.assertEqual(stored_entity["id"], "pay_TEST9")
        self.assertEqual(stored_entity["amount"], 120050)
        self.assertEqual(stored_entity["currency"], "INR")

    def test_same_payment_with_a_different_event_type_is_not_deduped(self):
        order = self.make_pending_order()

        first = self.deliver(
            self.capture_event(order, event="payment.authorized"),
            event_id="evt_AUTH_ONLY",
        )
        second = self.deliver(
            self.capture_event(order, event="payment.captured"),
            event_id="evt_CAP_AFTER_AUTH",
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(PaymentEvent.objects.count(), 2)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_CAP_AFTER_AUTH").outcome,
            PaymentEvent.Outcome.APPLIED,
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")


class MaintenanceModeWebhookTests(WebhookTestCase):
    """A closed store records a signed capture but moves no money; the stored
    delivery is replayed through the same handler when it reopens."""

    def _set_maintenance(self, active):
        # Same app-registry read as the gate: the orders layer may not import
        # ops directly.
        row = apps.get_model("ops", "SiteSettings").load()
        row.maintenance_mode = active
        row.save()
        return row

    def test_capture_is_recorded_and_not_applied_under_maintenance(self):
        order = self.make_pending_order()
        self._set_maintenance(True)

        response = self.deliver(self.capture_event(order), event_id="evt_MAINT_DEFER")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["outcome"], PaymentEvent.Outcome.RECORDED)
        event = PaymentEvent.objects.get(event_id="evt_MAINT_DEFER")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED)
        self.assertEqual(event.order, order)
        self.assertEqual(event.amount, Decimal("1200.50"))
        self.assertEqual(event.gateway_payment_id, "pay_TEST9")
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "pending")
        self.assertIsNone(order.paid_at)
        self.assertFalse(OrderStatusEvent.objects.exists())
        self.assertFalse(
            AuditEvent.objects.filter(
                event_type__in=[
                    AuditEvent.EventType.PAYMENT_VERIFIED,
                    AuditEvent.EventType.ORDER_PAID,
                ]
            ).exists()
        )
        self.assertFalse(NotificationOutbox.objects.exists())

    def test_recorded_capture_replays_through_the_same_handler(self):
        # Imported here, not at module scope: the base tree has no replay
        # symbol, and this test must fail by assertion there, not by
        # collection error.
        from orders import webhooks as webhook_module

        self.assertTrue(hasattr(webhook_module, "replay_recorded_event"))
        replay = webhook_module.replay_recorded_event

        order = self.make_pending_order()
        self._set_maintenance(True)
        self.deliver(self.capture_event(order), event_id="evt_MAINT_REPLAY")
        event = PaymentEvent.objects.get(event_id="evt_MAINT_REPLAY")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED)

        self._set_maintenance(False)
        outcome = replay(event)

        self.assertEqual(outcome, PaymentEvent.Outcome.APPLIED)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        event.refresh_from_db()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)

        # The replay is the same idempotent handler: a second drain of the
        # same row has no second effect.
        self.assertEqual(replay(event), PaymentEvent.Outcome.APPLIED)
        self.assertEqual(OrderStatusEvent.objects.count(), 1)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_PAID
            ).count(),
            1,
        )

    def test_redelivery_after_maintenance_reconciles_the_recorded_capture(self):
        order = self.make_pending_order()
        self._set_maintenance(True)
        first = self.deliver(self.capture_event(order), event_id="evt_MAINT_RETRY")
        self.assertEqual(first.json()["outcome"], PaymentEvent.Outcome.RECORDED)

        self._set_maintenance(False)
        second = self.deliver(self.capture_event(order), event_id="evt_MAINT_RETRY")

        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(second.json()["status"], "duplicate")
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_MAINT_RETRY").outcome,
            PaymentEvent.Outcome.APPLIED,
        )
        self.assertEqual(OrderStatusEvent.objects.count(), 1)

    def test_oversized_deferred_capture_keeps_amount_and_replays(self):
        # Devin #147: the >bound skeleton must retain amount/currency or the
        # maintenance replay can never capture.
        from orders import webhooks as webhook_module

        self.assertTrue(hasattr(webhook_module, "replay_recorded_event"))
        order = self.make_pending_order()
        body = self.capture_event(order)
        for index in range(60):
            body["payload"][f"extra{index}"] = {
                "entity": {"id": f"x{index}", "status": "y" * 200}
            }
        self._set_maintenance(True)

        response = self.deliver(body, event_id="evt_MAINT_BIG")

        self.assertEqual(response.status_code, 200, response.content)
        event = PaymentEvent.objects.get(event_id="evt_MAINT_BIG")
        self.assertLessEqual(
            len(json.dumps(event.payload).encode("utf-8")),
            webhook_module.PAYMENT_EVENT_PAYLOAD_MAX_BYTES,
        )
        stored = event.payload["payload"]["payment"]["entity"]
        self.assertEqual(stored["amount"], 120050)
        self.assertEqual(stored["currency"], "INR")
        self.assertEqual(stored["id"], "pay_TEST9")
        self.assertEqual(stored["order_id"], order.razorpay_order_id)
        self.assertEqual(stored["status"], "captured")

        self._set_maintenance(False)
        self.assertEqual(
            webhook_module.replay_recorded_event(event),
            PaymentEvent.Outcome.APPLIED,
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.status, "confirmed")

    def test_a_pre_upgrade_skeleton_capture_still_replays(self):
        # Devin #179: an oversized capture stored BEFORE status joined the
        # skeleton fields has no entity status; its replay must not strand
        # on the C4 gate (it passed every other gate when recorded).
        from orders import webhooks as webhook_module

        order = self.make_pending_order()
        body = self.capture_event(order)
        for index in range(60):
            body["payload"][f"extra{index}"] = {
                "entity": {"id": f"x{index}", "status": "y" * 200}
            }
        self._set_maintenance(True)
        self.assertEqual(
            self.deliver(body, event_id="evt_MAINT_LEGACY").status_code, 200
        )
        event = PaymentEvent.objects.get(event_id="evt_MAINT_LEGACY")
        legacy_payload = json.loads(json.dumps(event.payload))
        legacy_payload["payload"]["payment"]["entity"].pop("status")
        PaymentEvent.objects.filter(pk=event.pk).update(payload=legacy_payload)
        event.refresh_from_db()

        self._set_maintenance(False)
        self.assertEqual(
            webhook_module.replay_recorded_event(event),
            PaymentEvent.Outcome.APPLIED,
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")

    def test_drain_command_replays_a_recorded_capture_once(self):
        from django.core.management import call_command, get_commands

        self.assertIn("drain_recorded_captures", get_commands())

        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)
        hold = self.hold_for(order, product, quantity=2)
        self._set_maintenance(True)
        self.deliver(self.capture_event(order), event_id="evt_MAINT_DRAIN")
        self._set_maintenance(False)

        first = StringIO()
        call_command("drain_recorded_captures", stdout=first)

        self.assertIn(
            "examined 1 recorded capture(s); applied 1; failed 0",
            first.getvalue(),
        )
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_MAINT_DRAIN").outcome,
            PaymentEvent.Outcome.APPLIED,
        )
        self.assertEqual(OrderStatusEvent.objects.count(), 1)
        product.refresh_from_db()
        hold.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(hold.status, StockReservation.Status.CONVERTED)
        movement = StockMovement.objects.get()
        self.assertEqual(movement.product, product)
        self.assertEqual(movement.delta, -2)
        self.assertEqual(movement.stock_after, 8)
        self.assertEqual(
            NotificationOutbox.objects.filter(
                event_type=AuditEvent.EventType.ORDER_PAID
            ).count(),
            1,
        )

        # The row is no longer RECORDED, so the next tick is a clean no-op.
        second = StringIO()
        call_command("drain_recorded_captures", stdout=second)

        self.assertIn(
            "examined 0 recorded capture(s); applied 0; failed 0",
            second.getvalue(),
        )
        self.assertEqual(OrderStatusEvent.objects.count(), 1)
        self.assertEqual(StockMovement.objects.count(), 1)
        self.assertEqual(
            NotificationOutbox.objects.filter(
                event_type=AuditEvent.EventType.ORDER_PAID
            ).count(),
            1,
        )
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_PAID
            ).count(),
            1,
        )

    def test_drain_does_nothing_while_maintenance_is_active(self):
        from django.core.management import call_command, get_commands

        self.assertIn("drain_recorded_captures", get_commands())
        order = self.make_pending_order()
        self._set_maintenance(True)
        self.deliver(self.capture_event(order), event_id="evt_MAINT_CLOSED")
        from orders import replay as replay_module

        with patch.object(replay_module, "replay_recorded_event") as replay:
            out = StringIO()
            call_command("drain_recorded_captures", stdout=out)

        replay.assert_not_called()
        self.assertIn("maintenance is active", out.getvalue())
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_MAINT_CLOSED").outcome,
            PaymentEvent.Outcome.RECORDED,
        )

    def test_drain_only_replays_capture_events(self):
        from django.core.management import call_command, get_commands

        self.assertIn("drain_recorded_captures", get_commands())
        order = self.make_pending_order()
        self._set_maintenance(True)
        self.deliver(self.capture_event(order), event_id="evt_CAPTURE_ONLY")
        self._set_maintenance(False)
        PaymentEvent.objects.create(
            event_id="evt_REFUND_RECORDED_ONLY",
            event_type="refund.processed",
            payload={},
            outcome=PaymentEvent.Outcome.RECORDED,
        )
        from orders import replay as replay_module

        with patch.object(
            replay_module,
            "replay_recorded_event",
            wraps=replay_module.replay_recorded_event,
        ) as replay:
            call_command("drain_recorded_captures", stdout=StringIO())

        self.assertEqual(
            [call.args[0].event_id for call in replay.call_args_list],
            ["evt_CAPTURE_ONLY"],
        )
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_REFUND_RECORDED_ONLY").outcome,
            PaymentEvent.Outcome.RECORDED,
        )

    def test_drain_continues_past_a_poison_recorded_event(self):
        from django.core.management import call_command, get_commands

        self.assertIn("drain_recorded_captures", get_commands())
        poisoned = self.make_pending_order(
            username="poisoned", gateway_order="order_POISON"
        )
        survivor = self.make_pending_order(
            username="survivor", gateway_order="order_SURVIVOR"
        )
        self._set_maintenance(True)
        self.deliver(self.capture_event(poisoned), event_id="evt_POISON_RECORDED")
        self.deliver(self.capture_event(survivor), event_id="evt_SURVIVOR")
        self._set_maintenance(False)
        from orders import replay as replay_module

        real_replay = replay_module.replay_recorded_event

        def selective(event):
            if event.event_id == "evt_POISON_RECORDED":
                raise RuntimeError("poison row")
            return real_replay(event)

        out = StringIO()
        with patch.object(
            replay_module, "replay_recorded_event", side_effect=selective
        ):
            with self.assertLogs(replay_module.logger, level="ERROR") as logs:
                call_command("drain_recorded_captures", stdout=out)

        self.assertIn(
            "examined 2 recorded capture(s); applied 1; failed 1",
            out.getvalue(),
        )
        self.assertIn("evt_POISON_RECORDED", "\n".join(logs.output))
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_POISON_RECORDED").outcome,
            PaymentEvent.Outcome.RECORDED,
        )
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_SURVIVOR").outcome,
            PaymentEvent.Outcome.APPLIED,
        )
        poisoned.refresh_from_db()
        survivor.refresh_from_db()
        self.assertEqual(poisoned.payment_status, "pending")
        self.assertEqual(survivor.payment_status, "captured")

    def test_replay_locks_the_event_row_before_rechecking_outcome(self):
        from orders import webhooks as webhook_module

        self.assertTrue(hasattr(webhook_module, "replay_recorded_event"))
        order = self.make_pending_order()
        self._set_maintenance(True)
        self.deliver(self.capture_event(order), event_id="evt_MAINT_LOCK")
        event = PaymentEvent.objects.get(event_id="evt_MAINT_LOCK")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED)
        self._set_maintenance(False)

        with _LockedReadRecorder() as recorded:
            outcome = webhook_module.replay_recorded_event(event)

        self.assertEqual(outcome, PaymentEvent.Outcome.APPLIED)
        locks = recorded.for_table(PaymentEvent._meta.db_table)
        self.assertEqual(len(locks), 1)
        self.assertEqual(locks[0], ())

    def test_replay_leaves_an_already_decided_event_untouched(self):
        from orders import webhooks as webhook_module

        self.assertTrue(hasattr(webhook_module, "replay_recorded_event"))
        event = PaymentEvent.objects.create(
            event_id="evt_ALREADY_APPLIED",
            event_type="payment.captured",
            payload={},
            outcome=PaymentEvent.Outcome.APPLIED,
        )

        with patch.object(webhook_module, "_apply_event") as apply_event:
            self.assertEqual(
                webhook_module.replay_recorded_event(event),
                PaymentEvent.Outcome.APPLIED,
            )

        apply_event.assert_not_called()

    def test_beat_schedule_and_task_invoke_the_drain(self):
        import os
        import tempfile

        from celery import current_app
        from celery.beat import Service
        from django.conf import settings

        self.assertTrue(hasattr(settings, "CELERY_BEAT_EXTRA_SCHEDULE"))
        self.assertNotIn("drain_recorded_captures", settings.CELERY_BEAT_SCHEDULE)
        self.assertIn("drain_recorded_captures", settings.CELERY_BEAT_EXTRA_SCHEDULE)
        entry = settings.CELERY_BEAT_EXTRA_SCHEDULE["drain_recorded_captures"]
        self.assertEqual(entry["task"], "orders.tasks.drain_recorded_captures")
        self.assertEqual(settings.CELERY_BEAT_DRAIN_RECORDED_CAPTURES_SECONDS, 60)
        self.assertEqual(entry["schedule"].run_every, timedelta(seconds=60))

        # Real Service startup: Celery builds and merges the base schedule
        # before it emits beat_init, so the drain must be added to the live
        # scheduler there; a direct signal with a fake sender proves nothing.
        class StopBeat(Exception):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            service = Service(
                app=current_app,
                schedule_filename=os.path.join(tmp, "celerybeat-schedule"),
            )
            # Keep the scheduler open after the interrupted start so the
            # persisted entries can be read, then close it explicitly.
            with patch.object(service, "sync"):
                with patch.object(Scheduler, "tick", side_effect=StopBeat):
                    with self.assertRaises(StopBeat):
                        service.start()
                scheduled = dict(service.scheduler.schedule)
            service.scheduler.close()

        self.assertIn("expire_reservations", scheduled)
        self.assertIn("drain_notification_outbox", scheduled)
        self.assertIn("purge_notification_outbox", scheduled)
        self.assertIn("drain_recorded_captures", scheduled)
        self.assertEqual(
            scheduled["drain_recorded_captures"].task,
            "orders.tasks.drain_recorded_captures",
        )

        from orders import tasks as order_tasks

        with patch.object(order_tasks, "call_command") as call_command_mock:
            order_tasks.drain_recorded_captures()

        call_command_mock.assert_called_once_with(
            "drain_recorded_captures", verbosity=0
        )


class MaintenanceReplayCommandTests(WebhookTestCase):
    """The operator's reopening command drains recorded captures through the
    same idempotent handler and is safe to repeat."""

    def _set_maintenance(self, active):
        row = apps.get_model("ops", "SiteSettings").load()
        row.maintenance_mode = active
        row.save()
        return row

    def test_dry_run_lists_recorded_captures_without_writing(self):
        from django.core.management import get_commands

        self.assertIn("replay_maintenance_captures", get_commands())
        order = self.make_pending_order()
        self._set_maintenance(True)
        self.deliver(self.capture_event(order), event_id="evt_MAINT_CMD")

        out = StringIO()
        call_command("replay_maintenance_captures", "--dry-run", stdout=out)

        self.assertIn("evt_MAINT_CMD", out.getvalue())
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_MAINT_CMD").outcome,
            PaymentEvent.Outcome.RECORDED,
        )

    def test_command_replays_recorded_captures_once(self):
        from django.core.management import get_commands

        self.assertIn("replay_maintenance_captures", get_commands())
        order = self.make_pending_order()
        self._set_maintenance(True)
        self.deliver(self.capture_event(order), event_id="evt_MAINT_CMD_APPLY")
        self._set_maintenance(False)

        out = StringIO()
        call_command("replay_maintenance_captures", stdout=out)

        self.assertIn("applied=1", out.getvalue())
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")

        # A second run has nothing left to drain.
        again = StringIO()
        call_command("replay_maintenance_captures", stdout=again)
        self.assertIn("applied=0", again.getvalue())
        self.assertIn("still_recorded=0", again.getvalue())

    def test_manual_replay_is_safe_while_maintenance_is_still_on(self):
        from django.core.management import get_commands

        self.assertIn("replay_maintenance_captures", get_commands())
        order = self.make_pending_order()
        self._set_maintenance(True)
        self.deliver(self.capture_event(order), event_id="evt_MANUAL_CLOSED")

        out = StringIO()
        call_command("replay_maintenance_captures", stdout=out)

        # The manual command delegates with respect_maintenance=False, so the
        # shared handler sees the row and returns it to the queue; it does not
        # apply money while the store is closed.
        self.assertIn("applied=0", out.getvalue())
        self.assertIn("still_recorded=1", out.getvalue())
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_MANUAL_CLOSED").outcome,
            PaymentEvent.Outcome.RECORDED,
        )

    def test_core_defaults_to_the_maintenance_noop(self):
        from django.core.management import get_commands

        self.assertIn("drain_recorded_captures", get_commands())
        from orders.replay import replay_recorded_captures

        self._set_maintenance(True)
        counts = replay_recorded_captures()

        self.assertTrue(counts["maintenance"])
        self.assertEqual(counts["examined"], 0)


class CaptureReconciliationTests(WebhookTestCase):
    def test_capture_event_for_an_unknown_order_is_recorded_and_refused(self):
        # A validly-signed event about a gateway order this store never recorded is still a fact about
        # a payment: it is kept, with no order to attach, and moves nothing.
        order = self.make_pending_order()
        body = self.capture_event(order)
        body["payload"]["payment"]["entity"]["order_id"] = "order_NOT_OURS"

        response = self.deliver(body, event_id="evt_TEST0009")

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get(event_id="evt_TEST0009")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        self.assertIsNone(event.order)
        self.assertEqual(event.gateway_payment_id, "pay_TEST9")
        self.assertEqual(event.amount, Decimal("1200.50"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertFalse(OrderStatusEvent.objects.exists())

    def test_event_naming_a_different_payment_is_recorded_and_refused(self):
        order = self.make_pending_order(gateway_payment="pay_REAL")
        body = self.capture_event(order, payment_id="pay_IMPOSTOR")

        response = self.deliver(body)

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        self.assertEqual(event.order, order)
        order.refresh_from_db()
        self.assertEqual(order.razorpay_payment_id, "pay_REAL")
        self.assertEqual(order.payment_status, "pending")

    def test_capture_for_a_different_amount_is_recorded_and_refused(self):
        order = self.make_pending_order()

        response = self.deliver(self.capture_event(order, amount_minor=999))

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        self.assertEqual(event.amount, Decimal("9.99"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertIsNone(order.paid_at)

    def test_capture_of_a_cancelled_order_is_recorded_and_refused(self):
        # #86 S2/G4: the amount/currency/entity gates prove this cancelled
        # order's captured money, so the capture is refused as a sale but
        # bound held-for-refund (status unmoved, no sale) instead of
        # vanishing unbound.
        order = self.make_pending_order()
        order.status = "cancelled"
        order.cancelled_at = order.created_at
        order.save(update_fields=["status", "cancelled_at"])
        hold = self.hold_stock(order)

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PaymentEvent.objects.get().outcome, PaymentEvent.Outcome.REFUSED
        )
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertIsNotNone(order.paid_at)
        self.assertIsNotNone(order.held_for_refund_at)
        self.assertEqual(order.razorpay_order_minor_units, 120050)
        self.assertEqual(order.refundable_remaining, Decimal("1200.50"))
        self.assertFalse(OrderStatusEvent.objects.exists())
        self.assertEqual(StockMovement.objects.count(), 0)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        audit = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH
        )
        self.assertEqual(audit.order, order)
        self.assertEqual(audit.detail["reason"], "capture_transition_refused")
        self.assertEqual(audit.detail["settlement"], "held_for_refund")
        self.assertEqual(audit.detail["order_status"], "cancelled")
        self.assertEqual(audit.detail["payment_status"], "pending")
        self.assertEqual(audit.detail["razorpay_payment_id"], "pay_TEST9")

        # The bound held money is compensatable through the existing seam:
        # a staff reservation for the full captured balance succeeds.
        from django.test import RequestFactory

        from orders.refunds import reserve_refund

        staff = self.make_user("cancelled-refund-staff")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        request = RequestFactory().post("/")
        request.user = staff
        reservation = reserve_refund(
            request,
            order_id=order.pk,
            reason="Cancelled held capture",
            idempotency_key="g4-cancelled-held",
        )
        self.assertEqual(reservation.refund.status, Refund.Status.PENDING)
        self.assertEqual(reservation.refund.amount, Decimal("1200.50"))

    def test_capture_of_an_advanced_order_binds_held_without_moving_it(self):
        # #86 S2/G4: shipped/delivered are equally un-transitionable to
        # confirmed; a provably-this-order capture binds held there too
        # and the order's status/fulfilment do not move.
        # Created in the advanced state: the save guards rightly refuse a
        # pending -> delivered shortcut after the fact.
        order = Order.objects.create(
            user=self.make_user(username="advanced-buyer"),
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            status="delivered",
            fulfilment_status="fulfilled",
            razorpay_order_id="order_TEST9",
        )
        order.order_number = f"ORD-2026-{order.pk:08d}"
        order.save(update_fields=["order_number"])

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PaymentEvent.objects.get().outcome, PaymentEvent.Outcome.REFUSED
        )
        order.refresh_from_db()
        self.assertEqual(order.status, "delivered")
        self.assertEqual(order.fulfilment_status, "fulfilled")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertIsNotNone(order.held_for_refund_at)
        self.assertFalse(OrderStatusEvent.objects.exists())

    def test_cancelled_capture_during_maintenance_is_replayed_after_reopen(self):
        # Devin #299 x #199-1 x #350: a closed store defers the bind rather
        # than refusing it terminally. The recorded delivery is replayed
        # through the same handler after reopening and binds held exactly
        # once; the replay queue (drain/healer) owns that retry.
        row = apps.get_model("ops", "SiteSettings").load()
        row.maintenance_mode = True
        row.save()
        self.addCleanup(self._reopen_store)
        order = self.make_pending_order()
        order.status = "cancelled"
        order.cancelled_at = order.created_at
        order.save(update_fields=["status", "cancelled_at"])

        response = self.deliver(self.capture_event(order), event_id="evt_G4MAINT")

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get(event_id="evt_G4MAINT")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.payment_status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.held_for_refund_at)
        self.assertFalse(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH
            ).exists()
        )

        self._reopen_store()
        replay_recorded_event(PaymentEvent.objects.get(pk=event.pk))

        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertIsNotNone(order.held_for_refund_at)
        audits = AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH
        )
        self.assertEqual(audits.count(), 1)
        self.assertEqual(audits.get().detail["settlement"], "held_for_refund")

        # Terminal after the replay: a second replay binds nothing again.
        replay_recorded_event(PaymentEvent.objects.get(pk=event.pk))
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH
            ).count(),
            1,
        )

    def _reopen_store(self):
        row = apps.get_model("ops", "SiteSettings").load()
        row.maintenance_mode = False
        row.save()

    def test_cod_capture_transition_refusal_binds_nothing(self):
        # #86 S2/G4 guard: COD money declares no captured edge and the
        # refund seam refuses COD outright, so a gateway capture naming a
        # COD order keeps the log-only refusal (its detector alert stays
        # gateway-side) and binds nothing.
        # Created in the COD state: cod_pending is an initial value, not
        # a payment edge an existing pending row may move along.
        order = Order.objects.create(
            user=self.make_user(username="cod-buyer"),
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            status="cancelled",
            payment_method="cod",
            payment_status="cod_pending",
            razorpay_order_id="order_TEST9",
        )
        order.order_number = f"ORD-2026-{order.pk:08d}"
        order.save(update_fields=["order_number"])

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PaymentEvent.objects.get().outcome, PaymentEvent.Outcome.REFUSED
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.held_for_refund_at)
        self.assertIsNone(order.paid_at)
        self.assertFalse(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                detail__settlement="held_for_refund",
            ).exists()
        )

    def test_early_refund_reconciles_when_a_cancelled_capture_binds_held(self):
        # #86 S2/G4: bind_held_capture reconciles refunds recorded before
        # the payment was bound, on the transition-refused site too.
        order = self.make_pending_order()
        early = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_G4EARLY",
                            "payment_id": "pay_TEST9",
                            "amount": 20000,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_G4",
        )
        self.assertEqual(early.status_code, 200)
        self.assertFalse(Refund.objects.exists())
        order.status = "cancelled"
        order.cancelled_at = order.created_at
        order.save(update_fields=["status", "cancelled_at"])

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        refund = Refund.objects.get(gateway_refund_id="rfnd_G4EARLY")
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.amount, Decimal("200.00"))
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertIsNotNone(order.held_for_refund_at)
        self.assertEqual(order.refundable_remaining, Decimal("1000.50"))

    def test_duplicate_capture_after_transition_bind_moves_nothing_twice(self):
        # #86 S2/G4 idempotency: a second delivery (new event id) of the
        # same captured payment lands on the already-captured branch; the
        # bind, stamp and single settlement audit are unchanged.
        order = self.make_pending_order()
        order.status = "cancelled"
        order.cancelled_at = order.created_at
        order.save(update_fields=["status", "cancelled_at"])

        first = self.deliver(self.capture_event(order))
        self.assertEqual(first.status_code, 200)
        order.refresh_from_db()
        held_at = order.held_for_refund_at
        self.assertIsNotNone(held_at)

        second = self.deliver(self.capture_event(order), event_id="evt_TEST0002_DUP")

        self.assertEqual(second.status_code, 200)
        # Same signed payload collapses on the dedup_key: one recorded
        # delivery, replayed without a second effect.
        self.assertEqual(PaymentEvent.objects.count(), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertEqual(order.held_for_refund_at, held_at)
        self.assertEqual(Refund.objects.count(), 0)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                detail__settlement="held_for_refund",
            ).count(),
            1,
        )

    def test_capture_with_a_malformed_entity_is_recorded_and_refused(self):
        order = self.make_pending_order()
        cases = [
            {"entity": "payment", "id": "pay_X", "amount": 120050},
            {
                "entity": "payment",
                "order_id": order.razorpay_order_id,
                "amount": 120050,
            },
            {
                "entity": "payment",
                "order_id": order.razorpay_order_id,
                "id": "pay_X",
                "amount": "1200.50",
            },
        ]

        for index, payment in enumerate(cases):
            with self.subTest(index=index):
                response = self.deliver(
                    {
                        "event": "payment.captured",
                        "payload": {"payment": {"entity": payment}},
                    },
                    event_id=f"evt_MALFORMED{index}",
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    PaymentEvent.objects.get(event_id=f"evt_MALFORMED{index}").outcome,
                    PaymentEvent.Outcome.REFUSED,
                )

        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(PaymentEvent.objects.count(), 3)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_MALFORMED2").amount,
            None,
        )

    def test_capture_with_a_negative_amount_is_recorded_and_refused(self):
        order = self.make_pending_order()

        response = self.deliver(self.capture_event(order, amount_minor=-100))

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        self.assertIsNone(event.amount)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def test_database_failure_that_is_not_a_replay_is_surfaced_for_retry(self):
        # An IntegrityError that is not the event_id collision cannot be classified as a replay, so it
        # is raised instead of acknowledged -- a 5xx tells the provider to redeliver.
        order = self.make_pending_order()
        self.client.raise_request_exception = False
        self.addCleanup(setattr, self.client, "raise_request_exception", True)

        with patch.object(
            PaymentEvent.objects,
            "create",
            side_effect=IntegrityError("some other constraint"),
        ):
            response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 500)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertFalse(PaymentEvent.objects.exists())

    def test_capture_converted_the_orders_live_stock_holds(self):
        order = self.make_pending_order()
        active = self.hold_stock(order)
        released = self.hold_stock(order, status=StockReservation.Status.RELEASED)

        self.deliver(self.capture_event(order))

        active.refresh_from_db()
        released.refresh_from_db()
        self.assertEqual(active.status, StockReservation.Status.CONVERTED)
        self.assertEqual(released.status, StockReservation.Status.RELEASED)

    def test_the_customer_is_notified_by_the_reconciled_capture(self):
        order = self.make_pending_order()

        self.deliver(self.capture_event(order))

        self.assertEqual(len(mail.outbox), 0)
        row = NotificationOutbox.objects.get(event_type=AuditEvent.EventType.ORDER_PAID)
        self.assertEqual(row.status, NotificationOutbox.Status.PENDING)
        notifications.drain_notifications()
        self.assertEqual(len(mail.outbox), 1)
        # PR #148: confirmation subject carries order_number, never the pk.
        self.assertIn(order.order_number, mail.outbox[0].subject)
        self.assertNotIn(f"#{order.id}", mail.outbox[0].subject)

    def test_the_outbox_row_is_written_inside_the_capture_transaction(self):
        """Rollback-together: the outbox row is written inside the capture transaction, so it disappears with it."""
        order = self.make_pending_order()
        body = self.capture_event(order)

        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                self.deliver(body)
                self.assertEqual(
                    NotificationOutbox.objects.filter(
                        event_type=AuditEvent.EventType.ORDER_PAID
                    ).count(),
                    1,
                )
                raise RuntimeError("force rollback after the enqueue")
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def test_an_enqueue_failure_never_breaks_the_capture(self):
        order = self.make_pending_order()

        with patch.object(
            notifications,
            "enqueue",
            side_effect=RuntimeError("outbox unavailable"),
        ):
            response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(NotificationOutbox.objects.count(), 0)

    def test_capture_audit_rows_name_the_delivery(self):
        order = self.make_pending_order()

        self.deliver(self.capture_event(order))

        verified = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_VERIFIED
        )
        self.assertEqual(verified.order, order)
        self.assertEqual(
            AuditEvent.objects.get(event_type=AuditEvent.EventType.ORDER_PAID).order,
            order,
        )
        self.assertEqual(verified.detail["event_id"], "evt_TEST0001")
        self.assertEqual(verified.detail["razorpay_payment_id"], "pay_TEST9")
        paid = AuditEvent.objects.get(event_type=AuditEvent.EventType.ORDER_PAID)
        self.assertEqual(paid.order, order)
        self.assertEqual(paid.detail["total_amount"], "1200.50")

    def test_real_envelope_capture_applies_and_binds_the_payment(self):
        # The provider's delivery wraps the payment in payload.payment.entity;
        # the flat payload.payment shape is not a delivery it sends.
        order = self.make_pending_order()

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)
        self.assertEqual(event.order, order)
        self.assertEqual(event.amount, Decimal("1200.50"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")

    def test_flat_payload_shape_is_no_longer_accepted(self):
        order = self.make_pending_order()
        flat = {
            "entity": "event",
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": "payment",
                    "id": "pay_TEST9",
                    "amount": 120050,
                    "currency": "INR",
                    "order_id": order.razorpay_order_id,
                }
            },
        }

        response = self.deliver(flat)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PaymentEvent.objects.get().outcome, PaymentEvent.Outcome.REFUSED
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.paid_at)

    def test_capture_in_a_different_currency_is_recorded_and_refused(self):
        # AUD-008: the same numeric amount in another currency is not this
        # order's money. The body is readable by the pre-fix and fixed parsers,
        # so base applies the USD capture and head must refuse it.
        order = self.make_pending_order()
        order.currency = "INR"
        order.save(update_fields=["currency"])
        body = self.capture_event_both_readers(order, currency="USD")

        response = self.deliver(body)

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        self.assertEqual(event.amount, Decimal("1200.50"))
        order.refresh_from_db()
        self.assertEqual(order.currency, "INR")
        self.assertEqual(order.payment_status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.paid_at)

    def test_a_captured_event_whose_entity_is_not_captured_is_refused(self):
        # C4: the event type alone is insufficient - an authorized (not
        # captured) payment entity commits no sale and moves no stock.
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)
        self.hold_for(order, product, quantity=2)

        with self.assertLogs("orders.webhooks", level="WARNING") as logs:
            response = self.deliver(self.capture_event(order, status="authorized"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            any(
                "payment entity status 'authorized' is not 'captured'" in line
                for line in logs.output
            )
        )
        audit = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
            order=order,
        )
        self.assertEqual(audit.detail["entity_status"], "authorized")
        self.assertEqual(audit.detail["expected_status"], "captured")
        self.assertEqual(audit.detail["event_id"], "evt_TEST0001")
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertIsNone(order.paid_at)
        product.refresh_from_db()
        self.assertEqual(product.stock, 10)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_capture_with_an_unusable_currency_is_recorded_and_refused(self):
        # Missing or blank on either side cannot be reconciled; a blank order
        # currency would otherwise compare equal to a blank capture currency.
        missing_order = self.make_pending_order(
            gateway_order="order_CURRENCY0", username="currency-0"
        )
        missing = self.capture_event_both_readers(
            missing_order, payment_id="pay_CURRENCY0", currency=""
        )
        missing["payload"]["payment"].pop("currency", None)
        missing["payload"]["payment"]["entity"].pop("currency", None)

        blank_order = self.make_pending_order(
            gateway_order="order_CURRENCY1", username="currency-1"
        )
        blank = self.capture_event_both_readers(
            blank_order, payment_id="pay_CURRENCY1", currency=""
        )

        empty_order = self.make_pending_order(
            gateway_order="order_CURRENCY2", username="currency-2"
        )
        empty_order.currency = ""
        empty_order.save(update_fields=["currency"])
        empty = self.capture_event_both_readers(
            empty_order, payment_id="pay_CURRENCY2", currency="INR"
        )

        cases = [
            ("missing capture currency", missing_order, missing),
            ("blank capture currency", blank_order, blank),
            ("missing order currency", empty_order, empty),
        ]
        for index, (label, order, body) in enumerate(cases):
            with self.subTest(label=label):
                response = self.deliver(body, event_id=f"evt_CURRENCY{index}")

                self.assertEqual(response.status_code, 200)
                event = PaymentEvent.objects.get(event_id=f"evt_CURRENCY{index}")
                self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
                order.refresh_from_db()
                self.assertEqual(order.payment_status, "pending")
                self.assertIsNone(order.razorpay_payment_id)
                self.assertIsNone(order.paid_at)


class WebhookSaleCommitTests(WebhookTestCase):
    """A capture with no browser callback behind it must still decrement stock and write the ledger, not just convert the holds."""

    def test_capture_decrements_the_stock_its_order_sold(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)

        self.deliver(self.capture_event(order))

        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)

    def test_capture_writes_a_sale_ledger_row_for_each_line(self):
        # stock_after is the REAL post-decrement quantity and the actor is the system, not the buyer:
        # naming the customer as actor would misattribute the mutation.
        order = self.make_pending_order()
        product = self.add_item(order, quantity=3)

        self.deliver(self.capture_event(order))

        movements = list(StockMovement.objects.all())
        self.assertEqual(len(movements), 1)
        movement = movements[0]
        self.assertEqual(movement.product_id, product.id)
        self.assertEqual(movement.delta, -3)
        self.assertEqual(movement.reason, StockMovement.Reason.SALE)
        self.assertEqual(movement.stock_after, 7)
        self.assertIsNone(movement.created_by)
        self.assertEqual(movement.order_id, order.id)
        self.assertEqual(movement.note, f"Order #{order.id}")

    def test_capture_commits_every_line_of_a_multi_line_order(self):
        order = self.make_pending_order()
        first = self.add_item(order, quantity=1)
        second = self.make_product(name="Oud Royale", stock=4)
        self.add_item(order, product=second, quantity=2)

        self.deliver(self.capture_event(order))

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.variants.get().stock, 9)
        self.assertEqual(second.variants.get().stock, 2)
        self.assertEqual(StockMovement.objects.count(), 2)

    def test_capture_commits_the_sale_of_a_line_whose_product_row_is_gone(self):
        # OrderItem.product is on_delete=SET_NULL, so the line survives a catalogue delete; it must
        # still be refused as a shortage rather than silently skipped.
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)
        product.delete()

        self.deliver(self.capture_event(order))

        self.assertEqual(
            PaymentEvent.objects.get().outcome, PaymentEvent.Outcome.REFUSED
        )
        self.assertEqual(StockMovement.objects.count(), 0)


class WebhookStockSufficiencyTests(WebhookTestCase):
    def test_capture_with_stock_gone_sells_nothing_and_is_recorded(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PaymentEvent.objects.get().outcome, PaymentEvent.Outcome.REFUSED
        )
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 1)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_the_stock_conflict_is_recorded_for_reconciliation(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)

        self.deliver(self.capture_event(order), event_id="evt_RACE1")

        conflict = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_STOCK_CONFLICT
        )
        self.assertEqual(conflict.order, order)
        self.assertEqual(conflict.detail["product_id"], product.id)
        self.assertEqual(conflict.detail["requested"], 4)
        self.assertEqual(conflict.detail["available"], 1)
        self.assertEqual(conflict.detail["event_id"], "evt_RACE1")

    def test_an_unsellable_capture_does_not_convert_the_holds(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        hold = self.hold_for(order, product, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)

        self.deliver(self.capture_event(order))

        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)

    def test_a_conflict_does_not_strand_the_order_as_paid(self):
        # Fulfilment stays pending; the captured money is bound held-for-
        # refund (task: GH-105/T3), so paid_at records the gateway capture.
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)

        self.deliver(self.capture_event(order))

        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertIsNotNone(order.paid_at)
        self.assertIsNotNone(order.held_for_refund_at)
        self.assertEqual(order.razorpay_order_minor_units, 120050)

    def test_late_capture_blocked_by_rival_hold_binds_payment_for_refund(self):
        # task: GH-105/T3 — gateway money is already captured, so a stock
        # refusal must bind it (held, like the coupon path) rather than
        # stranding an unrefundable pending order; stock is never sold.
        from django.test import RequestFactory

        from orders.refunds import reserve_refund

        coupon = self.make_coupon(code="T3RACE", usage_limit=1)
        order = self.make_pending_order(username="late-buyer")
        product = self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        own_hold = self.hold_for(order, product, quantity=1)

        rival = self.make_pending_order(
            gateway_order="order_RIVAL", username="rival-buyer"
        )
        self.attach_coupon(rival, coupon)
        rival_hold = self.hold_for(rival, product, quantity=1)

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PaymentEvent.objects.get().outcome, PaymentEvent.Outcome.REFUSED
        )
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 1)
        self.assertEqual(StockMovement.objects.count(), 0)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)
        own_hold.refresh_from_db()
        self.assertEqual(own_hold.status, StockReservation.Status.RELEASED)
        rival_hold.refresh_from_db()
        self.assertEqual(rival_hold.status, StockReservation.Status.ACTIVE)

        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertIsNotNone(order.paid_at)

        staff = self.make_user("t3-refund-staff")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        request = RequestFactory().post("/")
        request.user = staff
        reservation = reserve_refund(
            request,
            order_id=order.pk,
            reason="T3 held capture",
            idempotency_key="t3-held-capture",
        )
        self.assertEqual(reservation.refund.status, Refund.Status.PENDING)
        self.assertEqual(reservation.refund.amount, Decimal("1200.50"))


class SharedSaleCommitIdempotencyTests(WebhookTestCase):
    def _capture_after_callback(self, order):
        self.api_login()
        self.razorpay_mock(order_id=order.razorpay_order_id)
        verify = self._verify(order)
        self.assertEqual(verify.status_code, 200, verify.data)
        return self.deliver(self.capture_event(order), event_id="evt_AFTER")

    def test_a_delivery_after_the_customer_callback_decrements_once(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)

        self._capture_after_callback(order)

        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_a_delivery_after_the_customer_callback_writes_no_second_ledger_row(
        self,
    ):
        order = self.make_pending_order()
        self.add_item(order, quantity=2)

        self._capture_after_callback(order)

        movement = StockMovement.objects.get()
        self.assertEqual(movement.delta, -2)
        self.assertEqual(movement.stock_after, 8)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_a_replayed_delivery_after_the_callback_records_its_refusal(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)

        response = self._capture_after_callback(order)

        self.assertEqual(response.status_code, 200)
        second = PaymentEvent.objects.get(event_id="evt_AFTER")
        self.assertEqual(second.outcome, PaymentEvent.Outcome.REFUSED)
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_the_callback_after_a_delivery_decrements_once(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)
        self.api_login()
        self.razorpay_mock(order_id=order.razorpay_order_id)

        self.assertEqual(self.deliver(self.capture_event(order)).status_code, 200)
        verify = self._verify(order)

        self.assertEqual(verify.status_code, 400, verify.data)
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(StockMovement.objects.count(), 1)


class RefundEventTests(WebhookTestCase):
    def test_refund_event_is_recorded_without_issuing_a_refund(self):
        order = self.make_pending_order(gateway_payment="pay_TEST9")
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["payment_status", "status"])

        response = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_TEST1",
                            "payment_id": "pay_TEST9",
                            "amount": 120050,
                            "status": "processed",
                        }
                    }
                },
            }
        )

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED)
        self.assertEqual(event.order, order)
        self.assertEqual(event.gateway_payment_id, "pay_TEST9")
        self.assertEqual(event.amount, Decimal("1200.50"))
        refund = Refund.objects.get()
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.gateway_refund_id, "rfnd_TEST1")
        self.assertEqual(refund.amount, Decimal("1200.50"))
        self.assertEqual(refund.kind, Refund.Kind.FULL)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertIsNone(refund.actor)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertIsNotNone(order.refunded_at)
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))

    def test_refund_webhook_enqueues_settled_mail_once(self):
        # Issue #110 (Devin #194): a webhook-recorded (out-of-band) refund
        # mails the customer too, exactly once across redeliveries.
        from django.core import mail as _mail

        from common import notifications as _notifications
        from common.models import NotificationOutbox

        order = self.make_pending_order(gateway_payment="pay_TEST9")
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["payment_status", "status"])
        body = {
            "event": "payment.refunded",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_TEST1",
                        "payment_id": "pay_TEST9",
                        "amount": 120050,
                        "status": "processed",
                    }
                }
            },
        }
        self.deliver(body)
        rows = NotificationOutbox.objects.filter(event_type="refund.settled")
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().payload["order"]["pk"], order.pk)
        # Redelivery under a new event id (payload varied so the handler
        # re-runs): still one row (gateway-id dedup).
        import copy

        body2 = copy.deepcopy(body)
        body2["payload"]["refund"]["entity"]["created_at"] = 1893456000
        self.deliver(body2, event_id="evt_TEST0002")
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="refund.settled").count(), 1
        )
        # A second, distinct gateway refund of the same amount mails too
        # (occurrence distinguishes equal-value refunds), with the amount
        # rendered from the payload contract.
        body3 = copy.deepcopy(body)
        body3["payload"]["refund"]["entity"]["id"] = "rfnd_TEST2"
        body3["payload"]["refund"]["entity"]["created_at"] = 1893456001
        self.deliver(body3, event_id="evt_TEST0003")
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="refund.settled").count(), 2
        )
        self.assertEqual(_notifications.drain_notifications().sent, 2)
        self.assertEqual(len(_mail.outbox), 2)
        for message in _mail.outbox:
            self.assertEqual(
                message.subject,
                f"Your Cartwright order {order.order_number} refund has been settled",
            )
            self.assertIn("Refund amount: 1200.50", message.body)

    def test_a_refund_in_the_wrong_currency_is_refused_and_books_nothing(self):
        # C6: a present entity currency that is not the order's is a
        # different debt - REFUSED recorded, zero Refund rows.
        order = self.make_pending_order(gateway_payment="pay_TEST9")
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["payment_status", "status"])

        with self.assertLogs("orders.webhooks", level="WARNING") as logs:
            response = self.deliver(
                {
                    "event": "payment.refunded",
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": "rfnd_WRONGCUR",
                                "payment_id": "pay_TEST9",
                                "amount": 120050,
                                "currency": "USD",
                                "status": "processed",
                            }
                        }
                    },
                },
                event_id="evt_REFUND_WRONGCUR",
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            any(
                line.split("orders.webhooks:", 1)[-1].startswith(
                    "Refund webhook evt_REFUND_WRONGCUR: refund currency "
                    f"'USD' does not match order {order.id} currency 'INR'; "
                    "nothing booked"
                )
                for line in logs.output
            )
        )
        audit = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
            order=order,
        )
        self.assertEqual(audit.detail["refund_currency"], "USD")
        self.assertEqual(audit.detail["order_currency"], "INR")
        self.assertEqual(audit.detail["event_id"], "evt_REFUND_WRONGCUR")
        event = PaymentEvent.objects.get(event_id="evt_REFUND_WRONGCUR")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        self.assertEqual(event.amount, Decimal("1200.50"))
        self.assertEqual(Refund.objects.count(), 0)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.refundable_remaining, Decimal("1200.50"))

    def test_a_refund_in_the_right_currency_still_books(self):
        order = self.make_pending_order(gateway_payment="pay_TEST9")
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["payment_status", "status"])

        response = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_RIGHTCUR",
                            "payment_id": "pay_TEST9",
                            "amount": 50000,
                            "currency": "INR",
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_RIGHTCUR",
        )

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get(event_id="evt_REFUND_RIGHTCUR")
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED)
        refund = Refund.objects.get()
        self.assertEqual(refund.amount, Decimal("500.00"))
        self.assertEqual(refund.gateway_refund_id, "rfnd_RIGHTCUR")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")

    def test_refund_amount_uses_the_bound_order_currency(self):
        order = self.make_pending_order(gateway_payment="pay_TEST9")
        Order.objects.filter(pk=order.pk).update(currency="JPY")
        order.refresh_from_db()

        response = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_JPY1",
                            "payment_id": "pay_TEST9",
                            "amount": 1000,
                            "status": "processed",
                        }
                    }
                },
            }
        )

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.order, order)
        self.assertEqual(event.amount, Decimal("1000.00"))

    def test_real_envelope_refund_echo_binds_the_payment(self):
        order = self.make_pending_order(gateway_payment="pay_TEST9")

        response = self.deliver(
            {
                "entity": "event",
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_REAL1",
                            "payment_id": "pay_TEST9",
                            "amount": 120050,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_REAL",
        )

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED)
        self.assertEqual(event.order, order)
        self.assertEqual(event.gateway_payment_id, "pay_TEST9")
        self.assertEqual(event.amount, Decimal("1200.50"))
        refund = Refund.objects.get()
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.gateway_refund_id, "rfnd_REAL1")
        self.assertEqual(refund.amount, Decimal("1200.50"))
        self.assertEqual(refund.status, Refund.Status.PROCESSED)

    def test_provider_spelling_of_a_settled_refund_is_also_recorded(self):
        order = self.make_pending_order(gateway_payment="pay_TEST9")

        response = self.deliver(
            {
                "event": "refund.processed",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_TEST2",
                            "payment_id": "pay_TEST9",
                            "amount": 5000,
                        }
                    }
                },
            },
            event_id="evt_REFUND2",
        )

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED)
        self.assertEqual(event.order, order)
        self.assertEqual(event.gateway_payment_id, "pay_TEST9")
        self.assertEqual(event.amount, Decimal("50.00"))
        refund = Refund.objects.get()
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.gateway_refund_id, "rfnd_TEST2")
        self.assertEqual(refund.amount, Decimal("50.00"))
        self.assertEqual(refund.kind, Refund.Kind.PARTIAL)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)

    def test_a_partial_out_of_band_refund_reduces_the_returnable_balance(self):
        order = self.make_pending_order(gateway_payment="pay_TEST9")
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["payment_status", "status"])

        response = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_OOB_PARTIAL",
                            "payment_id": "pay_TEST9",
                            "amount": 50000,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_OOB_PARTIAL",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Refund.objects.count(), 1)
        refund = Refund.objects.get()
        self.assertEqual(refund.gateway_refund_id, "rfnd_OOB_PARTIAL")
        self.assertEqual(refund.amount, Decimal("500.00"))
        self.assertEqual(refund.kind, Refund.Kind.PARTIAL)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertIsNone(refund.actor)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertIsNotNone(order.refunded_at)
        self.assertEqual(order.refundable_remaining, Decimal("700.50"))

    def test_the_bindable_refund_contract_is_explicit(self):
        self.assertTrue(
            hasattr(Order, "stamp_fulfilment_event"),
            "fulfilment timestamp writer missing",
        )
        from orders.webhooks import _bindable_refund

        self.assertTrue(_bindable_refund("pay_X", "rfnd_X", Decimal("10.00")))
        self.assertFalse(_bindable_refund("", "rfnd_X", Decimal("10.00")))
        self.assertFalse(_bindable_refund("pay_X", "", Decimal("10.00")))
        self.assertFalse(_bindable_refund("pay_X", "rfnd_X", None))
        self.assertFalse(_bindable_refund("pay_X", "r" * 101, Decimal("10.00")))

    def test_duplicate_refund_deliveries_with_different_event_ids_keep_one_row(self):
        order = self.make_pending_order(gateway_payment="pay_TEST9")
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["payment_status", "status"])
        body = {
            "event": "payment.refunded",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_DUP",
                        "payment_id": "pay_TEST9",
                        "amount": 120050,
                        "status": "processed",
                    }
                }
            },
        }

        first = self.deliver(body, event_id="evt_REFUND_DUP_A")
        second = self.deliver(body, event_id="evt_REFUND_DUP_B")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        # #113: same signed refund body under a fresh unsigned event-id is
        # recorded once (previously this asserted 2 PaymentEvents while the
        # Refund ledger correctly kept one row).
        self.assertEqual(PaymentEvent.objects.count(), 1)
        self.assertEqual(Refund.objects.count(), 1)
        refund = Refund.objects.get()
        self.assertEqual(refund.gateway_refund_id, "rfnd_DUP")
        self.assertEqual(refund.amount, Decimal("1200.50"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))

    def test_incomplete_then_complete_refund_notice_both_record(self):
        # Devin #147: amount/currency in the dedup key separates an
        # amount-less notice from the complete one that supersedes it.
        order = self.make_pending_order(gateway_payment="pay_TEST9")
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["payment_status", "status"])

        def notice(with_amount):
            entity = {
                "id": "rfnd_COMP",
                "payment_id": "pay_TEST9",
                "status": "processed",
            }
            if with_amount:
                entity.update({"amount": 120050, "currency": "INR"})
            return {
                "event": "payment.refunded",
                "payload": {"refund": {"entity": entity}},
            }

        self.assertEqual(
            self.deliver(notice(False), event_id="evt_RFND_INCOMPLETE").status_code, 200
        )
        self.assertEqual(Refund.objects.count(), 0)
        self.assertEqual(
            self.deliver(notice(True), event_id="evt_RFND_COMPLETE").status_code, 200
        )

        self.assertEqual(PaymentEvent.objects.count(), 2)
        self.assertEqual(Refund.objects.count(), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))

        replay = self.deliver(notice(True), event_id="evt_RFND_COMPLETE2")
        self.assertEqual(replay.json()["status"], "duplicate")
        self.assertEqual(PaymentEvent.objects.count(), 2)
        self.assertEqual(Refund.objects.count(), 1)

    def test_distinct_refunds_for_the_same_payment_are_not_deduped(self):
        # The dedup key includes the provider refund id: two different
        # refunds against one payment are two facts, not a replay.
        order = self.make_pending_order(gateway_payment="pay_TEST9")
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["payment_status", "status"])

        def refund_body(refund_id):
            return {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": refund_id,
                            "payment_id": "pay_TEST9",
                            "amount": 10000,
                            "status": "processed",
                        }
                    }
                },
            }

        self.assertEqual(
            self.deliver(refund_body("rfnd_PART_A"), event_id="evt_RFND_A").status_code,
            200,
        )
        self.assertEqual(
            self.deliver(refund_body("rfnd_PART_B"), event_id="evt_RFND_B").status_code,
            200,
        )

        self.assertEqual(PaymentEvent.objects.count(), 2)
        self.assertEqual(Refund.objects.count(), 2)
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("1000.50"))

    def test_a_webhook_echo_never_adopts_the_pending_reservation(self):
        # #168: adopt_pending=False at the webhook call site — the local
        # PENDING reservation stays exactly as reserved; the provider echo
        # lands on its own PROCESSED row until the seam settle coalesces it.
        order = self.make_pending_order(gateway_payment="pay_TEST9")
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["payment_status", "status"])
        pending = Refund.objects.create(
            order=order,
            amount=Decimal("1200.50"),
            reason="Return request #77: Damaged in transit",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PENDING,
            idempotency_key="return-request-77",
            reserved_until=timezone.now() + timedelta(minutes=10),
        )
        self.assertGreater(pending.reserved_until, timezone.now())

        response = self.deliver(
            {
                "event": "refund.processed",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_ECHO",
                            "payment_id": "pay_TEST9",
                            "amount": 120050,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_ECHO",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Refund.objects.count(), 2)
        pending.refresh_from_db()
        self.assertEqual(pending.status, Refund.Status.PENDING)
        self.assertIsNone(pending.gateway_refund_id)
        self.assertIsNotNone(pending.reserved_until)
        echo = Refund.objects.get(gateway_refund_id="rfnd_ECHO")
        self.assertEqual(echo.status, Refund.Status.PROCESSED)
        self.assertIsNone(echo.idempotency_key)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        # Transient until the seam settle coalesces the echo onto the
        # reservation: PROCESSED echo + still-active PENDING both deduct.
        self.assertEqual(order.refundable_remaining, Decimal("-1200.50"))

    def test_a_same_amount_webhook_echo_settles_the_attempt_that_called(self):
        # Two equal partial refunds are in flight. The second attempt's
        # webhook arrives before its gateway response. #168: it no longer
        # adopts the oldest same-amount reservation (first attempt stays
        # PENDING); settlement of the attempt that actually called
        # coalesces the keyless echo row instead of dying on the unique
        # provider id after the provider already moved the money.
        from django.test import RequestFactory

        from orders.refunds import issue_refund, reserve_refund

        order = self.make_pending_order(total="1000.00", gateway_payment="pay_TEST9")
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["payment_status", "status"])
        staff = self.make_user("refund-staff-same")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        staff.refresh_from_db()
        self.assertTrue(staff.is_staff)
        request = RequestFactory().post("/")
        request.user = staff

        first = reserve_refund(
            request,
            order_id=order.pk,
            amount=Decimal("200.00"),
            reason="First partial refund",
            idempotency_key="partial-a",
        ).refund
        observed = {}

        def gateway_side_effect(*args, **kwargs):
            response = self.deliver(
                {
                    "event": "payment.refunded",
                    "payload": {
                        "refund": {
                            "entity": {
                                "id": "rfnd_B",
                                "payment_id": "pay_TEST9",
                                "amount": 20000,
                                "status": "processed",
                            }
                        }
                    },
                },
                event_id="evt_SAME_B",
            )
            observed["webhook_status"] = response.status_code
            adopted = Refund.objects.get(pk=first.pk)
            observed["adopted_status"] = adopted.status
            observed["adopted_gateway"] = adopted.gateway_refund_id
            observed["echo_rows"] = Refund.objects.filter(
                gateway_refund_id="rfnd_B"
            ).count()
            return {"id": "rfnd_B"}

        client = self.razorpay_mock()
        client.refund.create.side_effect = gateway_side_effect
        receipt = issue_refund(
            request,
            order_id=order.pk,
            amount=Decimal("200.00"),
            reason="Second partial refund",
            idempotency_key="partial-b",
            source="API",
        )

        self.assertEqual(observed["webhook_status"], 200)
        self.assertEqual(observed["adopted_status"], Refund.Status.PENDING)
        self.assertIsNone(observed["adopted_gateway"])
        self.assertEqual(observed["echo_rows"], 1)
        self.assertEqual(receipt.refund.status, Refund.Status.PROCESSED)
        self.assertEqual(receipt.refund.gateway_refund_id, "rfnd_B")
        self.assertEqual(receipt.refund.amount, Decimal("200.00"))
        first.refresh_from_db()
        self.assertEqual(first.status, Refund.Status.PENDING)
        self.assertIsNone(first.gateway_refund_id)
        self.assertIsNotNone(first.reserved_until)
        self.assertEqual(Refund.objects.count(), 2)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("600.00"))

    def test_settlement_coalesces_a_webhook_row_for_the_same_refund(self):
        # A webhook recorded the provider refund as a fresh row (no local
        # reservation existed when it arrived); when the seam's own attempt
        # later settles under the same provider id, settlement coalesces the
        # echo row onto the operator's attempt instead of violating the
        # unique provider id after the money moved.
        from django.test import RequestFactory

        from orders.refunds import issue_refund

        order = self.make_pending_order(total="1000.00", gateway_payment="pay_TEST9")
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["payment_status", "status"])

        response = self.deliver(
            {
                "event": "refund.processed",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_ECHO2",
                            "payment_id": "pay_TEST9",
                            "amount": 20000,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_ECHO2",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Refund.objects.count(), 1)
        echoed = Refund.objects.get()
        self.assertEqual(echoed.gateway_refund_id, "rfnd_ECHO2")
        self.assertIsNone(echoed.idempotency_key)
        staff = self.make_user("refund-staff-echo")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        staff.refresh_from_db()
        self.assertTrue(staff.is_staff)
        request = RequestFactory().post("/")
        request.user = staff
        client = self.razorpay_mock()
        client.refund.create.return_value = {"id": "rfnd_ECHO2"}

        receipt = issue_refund(
            request,
            order_id=order.pk,
            amount=Decimal("200.00"),
            reason="Operator partial refund",
            idempotency_key="partial-echo",
            source="API",
        )

        self.assertEqual(Refund.objects.count(), 1)
        settled = Refund.objects.get()
        self.assertEqual(settled.pk, receipt.refund.pk)
        self.assertEqual(settled.idempotency_key, "partial-echo")
        self.assertEqual(settled.actor, staff)
        self.assertEqual(settled.status, Refund.Status.PROCESSED)
        self.assertEqual(settled.gateway_refund_id, "rfnd_ECHO2")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("800.00"))

    def test_a_refund_recorded_before_capture_is_reconciled_when_capture_binds(self):
        order = self.make_pending_order(
            total="1000.00", gateway_order="order_EARLY", gateway_payment=None
        )

        early = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_EARLY",
                            "payment_id": "pay_EARLY",
                            "amount": 20000,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_EARLY",
        )
        self.assertEqual(early.status_code, 200)
        self.assertFalse(Refund.objects.exists())

        # An early delivery whose amount is not money cannot become a ledger
        # row when capture binds the payment either.
        bad_amount = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_BADAMT",
                            "payment_id": "pay_EARLY",
                            "amount": "not-money",
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_EARLY_BAD",
        )
        self.assertEqual(bad_amount.status_code, 200)
        self.assertFalse(Refund.objects.exists())

        early2 = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_EARLY2",
                            "payment_id": "pay_EARLY",
                            "amount": 20000,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_EARLY2",
        )
        self.assertEqual(early2.status_code, 200)

        captured = self.deliver(
            self.capture_event(order, payment_id="pay_EARLY", amount_minor=100000),
            event_id="evt_CAPTURE_EARLY",
        )

        self.assertEqual(captured.status_code, 200)
        self.assertEqual(Refund.objects.count(), 2)
        refund = Refund.objects.get(gateway_refund_id="rfnd_EARLY")
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.amount, Decimal("200.00"))
        self.assertEqual(refund.kind, Refund.Kind.PARTIAL)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        early_event = PaymentEvent.objects.get(event_id="evt_REFUND_EARLY")
        self.assertEqual(early_event.order, order)
        order.refresh_from_db()
        self.assertEqual(order.razorpay_payment_id, "pay_EARLY")
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertIsNotNone(order.refunded_at)
        self.assertEqual(order.refundable_remaining, Decimal("600.00"))
        # Issue #110 (Devin #194): each reconciled early refund mails once;
        # equal amounts stay distinct via the gateway-id occurrence.
        from common.models import NotificationIntent, NotificationOutbox

        settled = NotificationOutbox.objects.filter(event_type="refund.settled")
        self.assertEqual(settled.count(), 2)
        self.assertEqual(
            set(
                NotificationIntent.objects.filter(
                    event_type="refund.settled"
                ).values_list("occurrence", flat=True)
            ),
            {"rfnd_EARLY", "rfnd_EARLY2"},
        )
        # Round 3 (mutmut3): the rendered reconcile mail itself is the
        # behavior — amount/order_number come from the fixture inputs
        # (20000 minor units, ORD-2026-<pk> mint in make_pending_order).
        from django.core import mail as _mail

        from common import notifications as _notifications

        self.assertEqual(_notifications.drain_notifications().sent, 3)
        refund_mails = [
            m for m in _mail.outbox if "refund has been settled" in m.subject
        ]
        self.assertEqual(len(refund_mails), 2)
        for message in refund_mails:
            self.assertEqual(
                message.subject,
                f"Your Cartwright order {order.order_number} refund has been settled",
            )
            self.assertIn(f"Order number: {order.order_number}", message.body)
            self.assertIn("Refund amount: 200.00", message.body)

    def _early_refund_pending_order(self):
        # Issue #86 S1/G3: a provider refund recorded (bare, RECORDED) before
        # any capture binds pay_TEST9, on an order the callback will verify.
        order = self.make_pending_order(
            total="1000.00", gateway_order="order_EARLYV", gateway_payment=None
        )
        self.add_item(order, quantity=1)
        early = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_EARLYV",
                            "payment_id": "pay_TEST9",
                            "amount": 20000,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_EARLYV",
        )
        self.assertEqual(early.status_code, 200)
        self.assertFalse(Refund.objects.exists())
        return order

    def test_a_refund_recorded_before_verify_is_reconciled_on_verify_success(self):
        order = self._early_refund_pending_order()
        self.api_login()
        self.razorpay_mock(order_id=order.razorpay_order_id)

        res = self._verify(order)

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            res.data,
            {
                "message": "Payment verified successfully",
                "order_id": order.id,
                "status": "confirmed",
                "razorpay_payment_id": "pay_TEST9",
            },
        )
        refund = Refund.objects.get(gateway_refund_id="rfnd_EARLYV")
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.amount, Decimal("200.00"))
        self.assertEqual(refund.kind, Refund.Kind.PARTIAL)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        early_event = PaymentEvent.objects.get(event_id="evt_REFUND_EARLYV")
        self.assertEqual(early_event.order, order)
        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertIsNotNone(order.refunded_at)
        self.assertEqual(order.refundable_remaining, Decimal("800.00"))
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="refund.settled").count(), 1
        )

    def test_verify_reconcile_of_an_already_reconciled_refund_moves_nothing_twice(
        self,
    ):
        order = self._early_refund_pending_order()
        self.api_login()
        self.razorpay_mock(order_id=order.razorpay_order_id)
        first = self._verify(order)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(Refund.objects.count(), 1)

        # The verify retry takes the already-processed branch and moves
        # nothing; the duplicate capture below then re-reconciles the same
        # recorded refund through the webhook path, also a no-op.
        second = self._verify(order)
        self.assertEqual(second.status_code, 400, second.data)
        self.assertEqual(second.data["error"], "This order has already been processed")

        # A later duplicate capture delivery reconciles a third time.
        captured = self.deliver(
            self.capture_event(order, payment_id="pay_TEST9", amount_minor=100000),
            event_id="evt_CAPTURE_EARLYV_AFTER",
        )
        self.assertEqual(captured.status_code, 200)

        self.assertEqual(Refund.objects.count(), 1)
        refund = Refund.objects.get(gateway_refund_id="rfnd_EARLYV")
        self.assertEqual(refund.amount, Decimal("200.00"))
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(
            NotificationOutbox.objects.filter(event_type="refund.settled").count(), 1
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("800.00"))

    def test_a_reconcile_failure_on_verify_success_rolls_back_the_capture(self):
        # Gate-audit P3 pin: the reconcile call lives INSIDE the capture
        # transaction, so a failure there rolls the whole capture back.
        # Moved outside the transaction it would raise after `confirmed`
        # committed, leaving paid money with no refund row.
        order = self._early_refund_pending_order()
        self.api_login()
        self.razorpay_mock(order_id=order.razorpay_order_id)
        self.client.raise_request_exception = False
        self.addCleanup(setattr, self.client, "raise_request_exception", True)

        with patch.object(
            payment_views,
            "_reconcile_recorded_refunds",
            side_effect=RuntimeError("reconcile down"),
        ):
            res = self._verify(order)

        self.assertEqual(res.status_code, 500)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertIsNone(order.razorpay_payment_id)
        self.assertEqual(order.payment_status, "pending")
        self.assertEqual(Refund.objects.count(), 0)
        self.assertFalse(
            NotificationOutbox.objects.filter(event_type="refund.settled").exists()
        )

    def test_an_early_wrong_currency_refund_is_never_reconciled_into_the_ledger(
        self,
    ):
        # C6 mirror on the capture-reconcile path: a refund recorded before
        # capture with a present-but-wrong currency must not book when the
        # capture binds the payment - and must not stop a later bindable
        # recorded refund (continue, not break) from reconciling.
        order = self.make_pending_order(
            total="1000.00", gateway_order="order_EARLYCUR", gateway_payment=None
        )
        wrong = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_EARLY_WRONGCUR",
                            "payment_id": "pay_EARLYCUR",
                            "amount": 20000,
                            "currency": "USD",
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_EARLY_WRONGCUR",
        )
        self.assertEqual(wrong.status_code, 200)
        # A non-string currency is the absent shape: bound-order rescale.
        odd = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_EARLY_ODDCUR",
                            "payment_id": "pay_EARLYCUR",
                            "amount": 30000,
                            "currency": 123,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_EARLY_ODDCUR",
        )
        self.assertEqual(odd.status_code, 200)
        self.assertFalse(Refund.objects.exists())

        with self.assertLogs("orders.webhooks", level="WARNING") as logs:
            captured = self.deliver(
                self.capture_event(
                    order, payment_id="pay_EARLYCUR", amount_minor=100000
                ),
                event_id="evt_CAPTURE_EARLYCUR",
            )

        self.assertEqual(captured.status_code, 200)
        self.assertTrue(
            any(
                line.split("orders.webhooks:", 1)[-1].startswith(
                    "Recorded refund evt_REFUND_EARLY_WRONGCUR currency "
                    f"'USD' does not match order {order.id} currency 'INR'; "
                    "not reconciled into the ledger"
                )
                for line in logs.output
            )
        )
        self.assertEqual(Refund.objects.count(), 1)
        refund = Refund.objects.get()
        self.assertEqual(refund.gateway_refund_id, "rfnd_EARLY_ODDCUR")
        self.assertEqual(refund.amount, Decimal("300.00"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("700.00"))

    def test_early_wrong_currency_refund_audits_once_and_never_relogs(self):
        # #186 A2: the reconcile mirror must audit a currency refusal like
        # the direct path (PAYMENT_REFERENCE_MISMATCH AuditEvent) and mark
        # the recorded event terminal, so a later bind does not re-log it.
        # A successfully reconciled early refund likewise leaves RECORDED.
        order = self.make_pending_order(
            total="1000.00", gateway_order="order_A186CUR", gateway_payment=None
        )
        wrong = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_A186_WRONGCUR",
                            "payment_id": "pay_A186CUR",
                            "amount": 20000,
                            "currency": "USD",
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_A186_WRONGCUR",
        )
        self.assertEqual(wrong.status_code, 200)
        odd = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_A186_ODDCUR",
                            "payment_id": "pay_A186CUR",
                            "amount": 30000,
                            "currency": 123,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_A186_ODDCUR",
        )
        self.assertEqual(odd.status_code, 200)
        self.assertFalse(Refund.objects.exists())
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                order=order,
            ).count(),
            0,
        )

        with self.assertLogs("orders.webhooks", level="WARNING") as logs:
            captured = self.deliver(
                self.capture_event(
                    order, payment_id="pay_A186CUR", amount_minor=100000
                ),
                event_id="evt_CAPTURE_A186CUR",
            )
        self.assertEqual(captured.status_code, 200)
        self.assertTrue(any("evt_REFUND_A186_WRONGCUR" in line for line in logs.output))
        mismatches = AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
            order=order,
        )
        self.assertEqual(mismatches.count(), 1)
        mismatch = mismatches.get()
        self.assertEqual(mismatch.detail["event_id"], "evt_REFUND_A186_WRONGCUR")
        self.assertEqual(mismatch.detail["refund_currency"], "USD")
        self.assertEqual(mismatch.detail["order_currency"], "INR")
        wrong_event = PaymentEvent.objects.get(event_id="evt_REFUND_A186_WRONGCUR")
        self.assertEqual(wrong_event.outcome, PaymentEvent.Outcome.REFUSED)
        self.assertEqual(wrong_event.order, order)
        odd_event = PaymentEvent.objects.get(event_id="evt_REFUND_A186_ODDCUR")
        self.assertEqual(odd_event.outcome, PaymentEvent.Outcome.APPLIED)
        self.assertEqual(odd_event.order, order)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(Refund.objects.get().gateway_refund_id, "rfnd_A186_ODDCUR")

        # A later bind re-runs reconcile (the duplicate-capture and held-
        # capture writers both call it): terminal rows are not reprocessed,
        # so nothing re-logs or re-audits.
        from orders.webhooks import _reconcile_recorded_refunds

        order.refresh_from_db()
        with self.assertNoLogs("orders.webhooks", level="WARNING"):
            _reconcile_recorded_refunds(order, "pay_A186CUR")
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                order=order,
            ).count(),
            1,
        )
        self.assertEqual(Refund.objects.count(), 1)

    def test_reconciled_currency_omitted_refund_stores_order_scale_amount(self):
        # Devin BUG: an early refund with no currency is recorded at the
        # default (INR) scale; reconciling into a KWD (3dp) order must
        # store the recalculated order-scale amount on the applied event,
        # not leave the default-scale figure behind.
        from orders.webhooks import _reconcile_recorded_refunds

        order = self.make_pending_order(
            total="1000.00", gateway_order="order_A186KWD", gateway_payment=None
        )
        order.currency = "KWD"
        order.payment_status = "captured"
        order.razorpay_payment_id = "pay_A186KWD"
        order.save(update_fields=["currency", "payment_status", "razorpay_payment_id"])
        event = PaymentEvent.objects.create(
            event_id="evt_REFUND_A186KWD",
            event_type="payment.refunded",
            gateway_payment_id="pay_A186KWD",
            amount=Decimal("1.00"),
            payload={
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_A186KWD",
                            "payment_id": "pay_A186KWD",
                            "amount": 100,
                            "status": "processed",
                        }
                    }
                }
            },
            outcome=PaymentEvent.Outcome.RECORDED,
        )

        _reconcile_recorded_refunds(order, "pay_A186KWD")

        event.refresh_from_db()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.APPLIED)
        self.assertEqual(event.amount, Decimal("0.10"))
        self.assertEqual(Refund.objects.get().amount, Decimal("0.10"))

    def test_reconciled_currency_omitted_inexact_refund_books_nothing(self):
        # Devin BUG on #114 S3: a KWD refund of 1015 fils is exact in the
        # currency but not in the 2-dp column. Reconciliation must not fall
        # back to the provisional default-scale amount (10.15 KWD, 100x the
        # refund), which would book a bogus refund and mark the order fully
        # refunded.
        from orders.webhooks import _reconcile_recorded_refunds

        order = self.make_pending_order(
            total="2.00", gateway_order="order_INEXACT", gateway_payment=None
        )
        order.currency = "KWD"
        order.payment_status = "captured"
        order.razorpay_payment_id = "pay_INEXACT"
        order.save(update_fields=["currency", "payment_status", "razorpay_payment_id"])
        event = PaymentEvent.objects.create(
            event_id="evt_REFUND_INEXACT",
            event_type="payment.refunded",
            gateway_payment_id="pay_INEXACT",
            amount=Decimal("10.15"),
            payload={
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_INEXACT",
                            "payment_id": "pay_INEXACT",
                            "amount": 1015,
                            "status": "processed",
                        }
                    }
                }
            },
            outcome=PaymentEvent.Outcome.RECORDED,
        )

        with self.assertLogs("orders.webhooks", level="WARNING") as logs:
            _reconcile_recorded_refunds(order, "pay_INEXACT")

        output = "\n".join(logs.output)
        self.assertIn("evt_REFUND_INEXACT", output)
        self.assertIn(
            "Recorded refund evt_REFUND_INEXACT amount 1015 cannot be "
            "stored exactly in KWD; not reconciled into the ledger",
            output,
        )
        event.refresh_from_db()
        self.assertEqual(event.order, order)
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        self.assertIsNone(event.amount)
        self.assertFalse(Refund.objects.exists())
        audit = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
            order=order,
        )
        self.assertEqual(audit.detail["reason"], "storage_inexact_refund")
        self.assertEqual(audit.detail["refund_amount_minor_units"], 1015)
        self.assertEqual(audit.detail["order_currency"], "KWD")

        # Terminal and bound means the aged delivery is ordinary history the
        # purge may expire - it can never be reconciled into a refund row.
        PaymentEvent.objects.filter(pk=event.pk).update(
            created_at=timezone.now() - timedelta(days=31)
        )
        call_command("purge_payment_events", days=30, stdout=StringIO())
        self.assertFalse(PaymentEvent.objects.filter(pk=event.pk).exists())
        self.assertFalse(Refund.objects.exists())

    def test_an_early_full_refund_is_never_credited_to_a_later_staff_request(self):
        # The provider refunded the payment in full out-of-band and its
        # webhook arrived before the store bound the payment. The checkout
        # callback then binds it (ledger still blind), staff start their own
        # full refund, and only then does the delayed capture webhook land:
        # reconciliation must record the earlier refund standalone, never
        # adopt the later reservation by amount. When the provider then
        # refuses the staff request (no money remains), the reservation
        # fails honestly instead of staying processed under the old id.
        from django.test import RequestFactory

        from orders.refunds import RefundGatewayRefused, RefundRefused, issue_refund

        order = self.make_pending_order(
            total="1000.00", gateway_order="order_STAFF", gateway_payment=None
        )
        early = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_EARLY_FULL",
                            "payment_id": "pay_STAFF",
                            "amount": 100000,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_EARLY_FULL",
        )
        self.assertEqual(early.status_code, 200)
        self.assertFalse(Refund.objects.exists())

        # The customer callback binds the payment; locally the order still
        # looks fully refundable because the early refund has no ledger row.
        order.razorpay_payment_id = "pay_STAFF"
        order.payment_status = "captured"
        order.status = "confirmed"
        order.save(update_fields=["razorpay_payment_id", "payment_status", "status"])
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("1000.00"))

        staff = self.make_user("refund-staff-early")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        staff.refresh_from_db()
        self.assertTrue(staff.is_staff)
        request = RequestFactory().post("/")
        request.user = staff
        observed = {}

        def gateway_side_effect(*args, **kwargs):
            captured = self.deliver(
                self.capture_event(order, payment_id="pay_STAFF", amount_minor=100000),
                event_id="evt_CAPTURE_STAFF",
            )
            observed["capture_status"] = captured.status_code
            reservation = Refund.objects.get(idempotency_key="staff-full")
            observed["reservation_status"] = reservation.status
            observed["reservation_gateway"] = reservation.gateway_refund_id
            raise razorpay.errors.BadRequestError("payment already refunded")

        client = self.razorpay_mock()
        client.refund.create.side_effect = gateway_side_effect
        with self.assertRaises(RefundGatewayRefused):
            issue_refund(
                request,
                order_id=order.pk,
                amount=None,
                reason="Staff full refund",
                idempotency_key="staff-full",
                source="API",
            )

        self.assertEqual(observed["capture_status"], 200)
        self.assertEqual(observed["reservation_status"], Refund.Status.PENDING)
        self.assertIsNone(observed["reservation_gateway"])
        self.assertEqual(Refund.objects.count(), 2)
        earlier = Refund.objects.get(gateway_refund_id="rfnd_EARLY_FULL")
        self.assertEqual(earlier.status, Refund.Status.PROCESSED)
        self.assertIsNone(earlier.idempotency_key)
        self.assertIsNone(earlier.actor)
        reservation = Refund.objects.get(idempotency_key="staff-full")
        self.assertEqual(reservation.status, Refund.Status.FAILED)
        self.assertEqual(reservation.failure_code, Refund.FailureCode.PROVIDER_REFUSED)
        self.assertIsNone(reservation.gateway_refund_id)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.refundable_remaining, Decimal("0.00"))

        # A keyed retry must not report the earlier refund as this request's
        # success: there is no balance left, so the seam refuses it.
        with self.assertRaises(RefundRefused):
            issue_refund(
                request,
                order_id=order.pk,
                amount=None,
                reason="Staff full refund",
                idempotency_key="staff-full",
                source="API",
            )

    def test_an_early_refund_id_bound_to_another_order_is_not_reconciled_twice(self):
        first = self.make_pending_order(
            total="1000.00",
            gateway_order="order_F1",
            gateway_payment="pay_F1",
            username="first-shared",
        )
        first.payment_status = "captured"
        first.status = "confirmed"
        first.save(update_fields=["payment_status", "status"])
        bound = self.deliver(
            {
                "event": "refund.processed",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_SHARED",
                            "payment_id": "pay_F1",
                            "amount": 20000,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_SHARED_FIRST",
        )
        self.assertEqual(bound.status_code, 200)
        self.assertEqual(
            Refund.objects.filter(gateway_refund_id="rfnd_SHARED").count(), 1
        )

        second = self.make_pending_order(
            total="1000.00",
            gateway_order="order_F2",
            gateway_payment=None,
            username="second-shared",
        )
        early = self.deliver(
            {
                "event": "refund.processed",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_SHARED",
                            "payment_id": "pay_F2",
                            "amount": 20000,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_SHARED_EARLY",
        )
        self.assertEqual(early.status_code, 200)

        captured = self.deliver(
            self.capture_event(second, payment_id="pay_F2", amount_minor=100000),
            event_id="evt_CAPTURE_F2",
        )

        self.assertEqual(captured.status_code, 200)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertFalse(Refund.objects.filter(order=second).exists())
        second.refresh_from_db()
        self.assertEqual(second.payment_status, "captured")
        self.assertIsNone(second.refunded_at)
        self.assertEqual(second.refundable_remaining, Decimal("1000.00"))

    def test_a_refund_id_already_bound_to_another_order_moves_nothing(self):
        first = self.make_pending_order(
            gateway_order="order_FIRST", gateway_payment="pay_FIRST", username="first"
        )
        first.payment_status = "captured"
        first.status = "confirmed"
        first.save(update_fields=["payment_status", "status"])
        second = self.make_pending_order(
            gateway_order="order_SECOND",
            gateway_payment="pay_SECOND",
            username="second",
        )
        second.payment_status = "captured"
        second.status = "confirmed"
        second.save(update_fields=["payment_status", "status"])
        Refund.objects.create(
            order=first,
            amount=Decimal("1200.50"),
            reason="Already reconciled",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_CONFLICT",
        )

        # A valid refund on the first order proves the webhook is writing
        # rows at all; the conflicting id below must not add one for the
        # second order.
        valid = self.deliver(
            {
                "event": "refund.processed",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_FIRST_OK",
                            "payment_id": "pay_FIRST",
                            "amount": 50000,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_FIRST_OK",
        )
        self.assertEqual(valid.status_code, 200)
        self.assertEqual(Refund.objects.filter(order=first).count(), 2)
        self.assertEqual(Refund.objects.filter(order=second).count(), 0)

        response = self.deliver(
            {
                "event": "refund.processed",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_CONFLICT",
                            "payment_id": "pay_SECOND",
                            "amount": 120050,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_CONFLICT",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Refund.objects.count(), 2)
        second.refresh_from_db()
        self.assertEqual(second.payment_status, "captured")
        self.assertIsNone(second.refunded_at)
        self.assertEqual(second.refundable_remaining, Decimal("1200.50"))

    def test_refund_event_without_a_payment_reference_is_recorded_bare(self):
        response = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {"refund": {"entity": {"id": "rfnd_X"}}},
            },
            event_id="evt_REFUND3",
        )

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.gateway_payment_id, "")
        self.assertIsNone(event.amount)
        self.assertIsNone(event.order)
        self.assertFalse(Refund.objects.exists())


class UnhandledEventTests(WebhookTestCase):
    def test_unhandled_event_type_is_recorded_and_moves_nothing(self):
        order = self.make_pending_order()

        response = self.deliver(
            {"event": "subscription.charged", "payload": {"subscription": {}}},
            event_id="evt_OTHER1",
        )

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED)
        self.assertEqual(event.event_type, "subscription.charged")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def test_payload_without_an_event_type_is_recorded_bare(self):
        response = self.deliver({"entity": "event"}, event_id="evt_OTHER2")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PaymentEvent.objects.get().outcome,
            PaymentEvent.Outcome.RECORDED,
        )


class MalformedDeliveryTests(WebhookTestCase):
    def test_oversized_event_id_is_refused_and_writes_no_row(self):
        # event_id is the replay key AND a bounded column: an oversized one is refused rather than
        # truncated, because SQLite would accept it and Postgres would raise DataError.
        order = self.make_pending_order()
        oversized = "evt_" + ("X" * PaymentEvent._meta.get_field("event_id").max_length)

        response = self.deliver(self.capture_event(order), event_id=oversized)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(PaymentEvent.objects.exists())
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def test_oversized_event_type_is_refused_and_writes_no_row(self):
        order = self.make_pending_order()
        body = self.capture_event(order)
        body["event"] = "e" * (
            PaymentEvent._meta.get_field("event_type").max_length + 1
        )

        response = self.deliver(body)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(PaymentEvent.objects.exists())
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")

    def test_oversized_payment_reference_is_recorded_and_refused(self):
        order = self.make_pending_order()
        oversized = "pay_" + (
            "Y" * PaymentEvent._meta.get_field("gateway_payment_id").max_length
        )

        response = self.deliver(self.capture_event(order, payment_id=oversized))

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.REFUSED)
        self.assertEqual(event.gateway_payment_id, "")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "pending")
        self.assertIsNone(order.razorpay_payment_id)

    def test_oversized_refund_reference_is_recorded_with_no_reference(self):
        self.make_pending_order(gateway_payment="pay_TEST9")
        oversized = "pay_" + (
            "Z" * PaymentEvent._meta.get_field("gateway_payment_id").max_length
        )

        response = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {"entity": {"id": "rfnd_X", "payment_id": oversized}}
                },
            },
            event_id="evt_REFUND_BIG",
        )

        self.assertEqual(response.status_code, 200)
        event = PaymentEvent.objects.get()
        self.assertEqual(event.outcome, PaymentEvent.Outcome.RECORDED)
        self.assertEqual(event.gateway_payment_id, "")
        self.assertIsNone(event.order)
        self.assertFalse(Refund.objects.exists())

    def test_signed_but_non_json_body_is_refused(self):
        response = self.deliver(None, event_id="evt_BAD1", raw=b"not json at all")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(PaymentEvent.objects.exists())

    def test_signed_but_non_object_json_body_is_refused(self):
        response = self.deliver(None, event_id="evt_BAD2", raw=b"[1, 2, 3]")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(PaymentEvent.objects.exists())

    def test_signed_delivery_with_an_undecodable_body_is_refused(self):
        response = self.deliver(None, event_id="evt_BAD3", raw=b"\xff\xfe\x00")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(PaymentEvent.objects.exists())


class EndpointShapeTests(WebhookTestCase):
    def test_delivery_needs_no_session_cookie_and_no_csrf_token(self):
        # The gateway holds no session cookie and cannot fetch a csrftoken, so the endpoint is past the
        # CSRF gate; a session cookie alone must not turn a signed delivery into a 403.
        order = self.make_pending_order()
        self.client.force_login(self.make_user(username="session-holder"))

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")

    def test_endpoint_declares_no_credential_class(self):
        self.assertEqual(razorpay_webhook.cls.authentication_classes, [])
        self.assertIn(
            AllowAny,
            razorpay_webhook.cls.permission_classes,
        )
        self.assertEqual(razorpay_webhook.cls.throttle_scope, "webhook")

    def test_get_is_not_allowed(self):
        response = self.client.get(WEBHOOK_URL)

        self.assertEqual(response.status_code, 405)


class PaymentMachineHelperTests(ApiTestCase):
    def test_status_for_payment_names_the_earliest_status_it_implies(self):
        self.assertEqual(status_for_payment("captured"), "confirmed")
        self.assertEqual(status_for_payment("pending"), "pending")

    def test_status_for_payment_is_none_where_the_legacy_status_cannot_say_it(self):
        self.assertIsNone(status_for_payment("refunded"))
        self.assertIsNone(status_for_payment("failed"))


class _LockedReadRecorder:
    """Lock-requesting reads are pinned on the QUERY, not SQL text: SQLite never emits FOR UPDATE, so an SQL-text pin would pass on Postgres and fail on SQLite for an unrelated reason."""

    def __enter__(self):
        self.locked_reads = []
        self._original = QuerySet._fetch_all

        def recording_fetch_all(queryset):
            if queryset.query.select_for_update:
                self.locked_reads.append(
                    (queryset.model._meta.db_table, tuple(queryset.query.order_by))
                )
            return self._original(queryset)

        self._patcher = patch.object(QuerySet, "_fetch_all", recording_fetch_all)
        self._patcher.start()
        return self

    def __exit__(self, *exc_info):
        self._patcher.stop()
        return False

    def for_table(self, table):
        return [order_by for name, order_by in self.locked_reads if name == table]


class WebhookCouponUsageTests(WebhookTestCase):
    def test_capture_consumes_the_coupons_usage(self):
        order = self.make_pending_order()
        coupon = self.make_coupon(code="WEBHOOK10", usage_limit=1)
        self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)

        self.deliver(self.capture_event(order))

        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)

    def test_capture_does_not_consume_usage_it_cannot_sell(self):
        order = self.make_pending_order()
        coupon = self.make_coupon(code="WEBHOOK20", usage_limit=1)
        product = self.add_item(order, quantity=4)
        self.attach_coupon(order, coupon)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)

        self.deliver(self.capture_event(order))

        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 0)

    def test_two_webhook_captures_against_a_limit_of_one_increment_once(self):
        coupon = self.make_coupon(code="SINGLEUSE", usage_limit=1)
        first = self.make_pending_order()
        self.add_item(first, quantity=1)
        self.attach_coupon(first, coupon)
        second = self.make_pending_order(
            gateway_order="order_TEST10", username="second-buyer"
        )
        second_product = self.add_item(second, quantity=1)
        self.attach_coupon(second, coupon)

        self.deliver(self.capture_event(first))
        self.deliver(
            self.capture_event(second, payment_id="pay_TEST10"),
            event_id="evt_SECOND",
        )

        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_TEST0001").outcome,
            PaymentEvent.Outcome.APPLIED,
        )
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_SECOND").outcome,
            PaymentEvent.Outcome.REFUSED,
        )
        second.refresh_from_db()
        # The money is captured and held for reconciliation/refund; it is
        # no longer a silently pending, unreferenced charge.
        self.assertEqual(second.payment_status, "captured")
        self.assertEqual(second.razorpay_payment_id, "pay_TEST10")
        second_product.refresh_from_db()
        self.assertEqual(second_product.stock, 10)

    def test_an_order_without_a_coupon_consumes_nothing(self):
        order = self.make_pending_order()
        self.add_item(order, quantity=1)

        self.deliver(self.capture_event(order))

        self.assertEqual(Coupon.objects.count(), 0)
        self.assertEqual(
            PaymentEvent.objects.get().outcome, PaymentEvent.Outcome.APPLIED
        )

    def test_a_deleted_coupon_leaves_the_order_committable(self):
        # Order.coupon is on_delete=SET_NULL, so deleting the coupon must not make the order
        # unsellable -- the service skips a NULL coupon rather than raising.
        order = self.make_pending_order()
        coupon = self.make_coupon(code="GONE10")
        product = self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)
        coupon.delete()

        self.deliver(self.capture_event(order))

        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 9)
        self.assertEqual(
            PaymentEvent.objects.get().outcome, PaymentEvent.Outcome.APPLIED
        )


class WebhookCouponIdempotencyTests(WebhookTestCase):
    def setUp(self):
        super().setUp()
        self.coupon = self.make_coupon(code="ONCEONLY", usage_limit=1)

    def _callback_then_delivery(self, order):
        self.api_login()
        self.razorpay_mock(order_id=order.razorpay_order_id)
        verify = self._verify(order)
        self.assertEqual(verify.status_code, 200, verify.data)
        return self.deliver(self.capture_event(order), event_id="evt_AFTER")

    def test_a_delivery_after_the_callback_does_not_consume_twice(self):
        order = self.make_pending_order()
        self.add_item(order, quantity=1)
        self.attach_coupon(order, self.coupon)

        self._callback_then_delivery(order)

        self.coupon.refresh_from_db()
        self.assertEqual(self.coupon.used_count, 1)

    def test_the_callback_after_a_delivery_does_not_consume_twice(self):
        order = self.make_pending_order()
        self.add_item(order, quantity=1)
        self.attach_coupon(order, self.coupon)
        self.api_login()
        self.razorpay_mock(order_id=order.razorpay_order_id)

        self.assertEqual(self.deliver(self.capture_event(order)).status_code, 200)
        verify = self._verify(order)

        self.assertEqual(verify.status_code, 400, verify.data)
        self.coupon.refresh_from_db()
        self.assertEqual(self.coupon.used_count, 1)

    def test_a_replayed_delivery_after_the_callback_consumes_nothing_more(self):
        order = self.make_pending_order()
        self.add_item(order, quantity=1)
        self.attach_coupon(order, self.coupon)

        self._callback_then_delivery(order)

        self.coupon.refresh_from_db()
        self.assertEqual(self.coupon.used_count, 1)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_AFTER").outcome,
            PaymentEvent.Outcome.REFUSED,
        )


class SaleCommitCouponTests(WebhookTestCase):
    def test_committing_twice_consumes_the_coupon_once(self):
        order = self.make_pending_order()
        coupon = self.make_coupon(code="TWICE", usage_limit=1)
        self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)

        commit_order_sale(order)
        order.payment_status = "captured"
        order.save(update_fields=["payment_status"])
        commit_order_sale(order)

        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)

    def test_a_capture_past_the_limit_raises_before_any_mutation(self):
        order = self.make_pending_order()
        coupon = self.make_coupon(code="FULL", usage_limit=1, used_count=1)
        product = self.add_item(order, quantity=2)
        self.attach_coupon(order, coupon)

        with self.assertRaises(CouponUsageExceeded) as caught:
            commit_order_sale(order)

        self.assertEqual(caught.exception.coupon_id, coupon.pk)
        self.assertEqual(caught.exception.used_count, 1)
        self.assertEqual(caught.exception.usage_limit, 1)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        product.refresh_from_db()
        self.assertEqual(product.stock, 10)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_a_reused_coupon_is_consumed_per_sale_not_once_ever(self):
        coupon = self.make_coupon(code="REUSABLE")
        first = self.make_pending_order()
        self.add_item(first, quantity=1)
        self.attach_coupon(first, coupon)
        second = self.make_pending_order(
            gateway_order="order_TEST11", username="second-buyer"
        )
        self.add_item(second, quantity=1)
        self.attach_coupon(second, coupon)

        commit_order_sale(first)
        commit_order_sale(second)

        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 2)

    def test_the_coupon_is_locked_after_the_products_not_before(self):
        # ABBA: both capture writers take the Coupon inside the service, so its lock order must be
        # products first, coupon second -- the order verify_payment already used.
        order = self.make_pending_order()
        coupon = self.make_coupon(code="LOCKORDER")
        self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)

        with _LockedReadRecorder() as recorded:
            commit_order_sale(order)

        acquired = [name for name, _ in recorded.locked_reads]
        self.assertIn(Product._meta.db_table, acquired)
        self.assertIn(Coupon._meta.db_table, acquired)
        self.assertLess(
            acquired.index(Product._meta.db_table),
            acquired.index(Coupon._meta.db_table),
            "the Coupon was locked before the products: a lock-order inversion",
        )


class CouponCaptureLimitTests(WebhookTestCase):
    """A capture may never push a coupon past its usage limit: the sale
    writer refuses it before the increment and the webhook records the
    refusal instead of an over-limit redemption."""

    def over_limit_events(self):
        return AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_COUPON_OVER_LIMIT
        )

    def invalid_coupon_events(self):
        return AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_COUPON_INVALID
        )

    def test_a_capture_within_the_limit_writes_no_refusal_row(self):
        order = self.make_pending_order()
        coupon = self.make_coupon(code="WITHIN1", usage_limit=1)
        self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(self.invalid_coupon_events().count(), 0)
        self.assertEqual(self.over_limit_events().count(), 0)

    def test_a_capture_that_exactly_reaches_the_limit_is_allowed(self):
        order = self.make_pending_order()
        coupon = self.make_coupon(code="EXACT2", usage_limit=2, used_count=1)
        self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)

        response = self.deliver(self.capture_event(order))

        self.assertEqual(response.status_code, 200)
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 2)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_TEST0001").outcome,
            PaymentEvent.Outcome.APPLIED,
        )
        self.assertEqual(self.invalid_coupon_events().count(), 0)
        self.assertEqual(self.over_limit_events().count(), 0)

    def test_a_capture_past_the_limit_is_refused_and_audited(self):
        order = self.make_pending_order()
        coupon = self.make_coupon(code="OVER1", usage_limit=1, used_count=1)
        product = self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)

        response = self.deliver(self.capture_event(order))

        # The delivery itself is recorded; the capture is refused.
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_TEST0001").outcome,
            PaymentEvent.Outcome.REFUSED,
        )
        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertIsNotNone(order.held_for_refund_at)
        self.assertEqual(order.razorpay_order_minor_units, 120050)
        product.refresh_from_db()
        self.assertEqual(product.stock, 10)

        event = self.invalid_coupon_events().get()
        self.assertEqual(event.category, AuditEvent.Category.PAYMENT)
        self.assertEqual(event.order, order)
        self.assertEqual(event.detail["coupon_id"], coupon.pk)
        self.assertEqual(event.detail["reason"], "usage_limit_reached")
        self.assertEqual(event.detail["settlement"], "held_for_refund")
        self.assertEqual(event.detail["used_count"], 1)
        self.assertEqual(event.detail["usage_limit"], 1)
        self.assertEqual(self.over_limit_events().count(), 0)

    def test_an_expired_hold_yields_the_slot_to_a_valid_hold(self):
        """A lapsed hold is best-effort: the order admitted after it has
        priority, so the late payment cannot take the freed slot."""
        coupon = self.make_coupon(code="PRIORITY", usage_limit=1)
        expired = self.make_pending_order(username="expired-buyer")
        self.add_item(expired, quantity=1)
        self.attach_coupon(expired, coupon)
        Order.objects.filter(pk=expired.pk).update(
            created_at=timezone.now() - timedelta(seconds=settings.RESERVATION_TTL + 1)
        )
        valid = self.make_pending_order(
            gateway_order="order_TEST10", username="valid-buyer"
        )
        self.add_item(valid, quantity=1)
        self.attach_coupon(valid, coupon)

        self.deliver(self.capture_event(expired))
        self.deliver(
            self.capture_event(valid, payment_id="pay_TEST10"),
            event_id="evt_SECOND",
        )

        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_TEST0001").outcome,
            PaymentEvent.Outcome.REFUSED,
        )
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_SECOND").outcome,
            PaymentEvent.Outcome.APPLIED,
        )
        expired.refresh_from_db()
        self.assertEqual(expired.payment_status, "captured")
        valid.refresh_from_db()
        self.assertEqual(valid.payment_status, "captured")

    def test_an_expired_hold_can_capture_when_no_valid_hold_took_the_slot(self):
        coupon = self.make_coupon(code="LATEOK", usage_limit=1)
        order = self.make_pending_order()
        self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(seconds=settings.RESERVATION_TTL + 1)
        )

        self.deliver(self.capture_event(order))

        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_TEST0001").outcome,
            PaymentEvent.Outcome.APPLIED,
        )

    def test_the_refused_capture_releases_the_stock_hold(self):
        order = self.make_pending_order()
        coupon = self.make_coupon(code="HOLDREL", usage_limit=1, used_count=1)
        product = self.add_item(order, quantity=2)
        self.attach_coupon(order, coupon)
        hold = self.hold_for(order, product, quantity=2)

        self.deliver(self.capture_event(order))

        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)

    def test_the_second_capture_of_a_single_use_code_is_refused(self):
        coupon = self.make_coupon(code="DOUBLEBURN", usage_limit=1)
        first = self.make_pending_order()
        self.add_item(first, quantity=1)
        self.attach_coupon(first, coupon)
        second = self.make_pending_order(
            gateway_order="order_TEST12", username="burn-two"
        )
        self.add_item(second, quantity=1)
        self.attach_coupon(second, coupon)

        self.deliver(self.capture_event(first))
        self.deliver(
            self.capture_event(second, payment_id="pay_TEST12"),
            event_id="evt_BURN2",
        )

        coupon.refresh_from_db()
        self.assertEqual(coupon.used_count, 1)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_TEST0001").outcome,
            PaymentEvent.Outcome.APPLIED,
        )
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_BURN2").outcome,
            PaymentEvent.Outcome.REFUSED,
        )
        event = self.invalid_coupon_events().get()
        self.assertEqual(event.order, second)
        self.assertEqual(event.detail["coupon_id"], coupon.pk)
        self.assertEqual(self.over_limit_events().count(), 0)

    def test_an_early_refund_is_reconciled_when_a_coupon_refused_capture_binds(self):
        # task: T-20261210-006 — the refund delivery lands before the
        # payment is bound, so it is recorded without a ledger row; the
        # coupon-refused (held) capture binds the payment and must
        # reconcile that recorded refund in the same transaction.
        order = self.make_pending_order(
            total="1000.00", gateway_order="order_HELD_EARLY", gateway_payment=None
        )
        coupon = self.make_coupon(code="HELDEARLY", usage_limit=1, used_count=1)
        self.add_item(order, quantity=1)
        self.attach_coupon(order, coupon)

        early = self.deliver(
            {
                "event": "payment.refunded",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_HELD_EARLY",
                            "payment_id": "pay_HELD_EARLY",
                            "amount": 20000,
                            "status": "processed",
                        }
                    }
                },
            },
            event_id="evt_REFUND_HELD_EARLY",
        )

        self.assertEqual(early.status_code, 200)
        self.assertFalse(Refund.objects.exists())

        captured = self.deliver(
            self.capture_event(order, payment_id="pay_HELD_EARLY", amount_minor=100000),
            event_id="evt_CAPTURE_HELD_EARLY",
        )

        self.assertEqual(captured.status_code, 200)
        self.assertEqual(
            PaymentEvent.objects.get(event_id="evt_CAPTURE_HELD_EARLY").outcome,
            PaymentEvent.Outcome.REFUSED,
        )
        self.assertEqual(Refund.objects.count(), 1)
        refund = Refund.objects.get()
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.gateway_refund_id, "rfnd_HELD_EARLY")
        self.assertEqual(refund.amount, Decimal("200.00"))
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.razorpay_payment_id, "pay_HELD_EARLY")
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("800.00"))


class SaleCommitServiceTests(WebhookTestCase):
    def test_committing_twice_decrements_once(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)

        commit_order_sale(order)
        order.payment_status = "captured"
        order.save(update_fields=["payment_status"])
        commit_order_sale(order)

        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_a_refunded_order_is_not_resold_by_a_later_commit(self):
        # A refunded order's sale was committed once and then unwound by the refund seam, so a stray
        # re-commit would take the units a second time for a sale that no longer exists.
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)
        order.payment_status = "captured"
        order.save(update_fields=["payment_status"])
        order.payment_status = "refunded"
        order.save(update_fields=["payment_status"])

        commit_order_sale(order)

        product.refresh_from_db()
        self.assertEqual(product.stock, 10)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_an_uncaptured_order_commits_even_from_the_failed_payment_value(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)
        order.payment_status = "failed"
        order.save(update_fields=["payment_status"])

        commit_order_sale(order)

        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_insufficient_stock_raises_and_writes_nothing(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=5)
        hold = self.hold_for(order, product, quantity=5)
        Product.objects.filter(pk=product.pk).update(stock=2)
        product.variants.update(stock=2)

        with self.assertRaises(StockUnavailable) as caught:
            commit_order_sale(order)

        self.assertEqual(caught.exception.product_id, product.id)
        self.assertEqual(caught.exception.requested, 5)
        self.assertEqual(caught.exception.available, 2)
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 2)
        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.ACTIVE)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_a_released_hold_is_not_resurrected_into_the_sale(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)
        hold = self.hold_for(order, product, quantity=2)
        StockReservation.objects.filter(pk=hold.pk).update(
            status=StockReservation.Status.RELEASED
        )

        commit_order_sale(order)

        hold.refresh_from_db()
        self.assertEqual(hold.status, StockReservation.Status.RELEASED)
        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)

    def test_an_order_with_no_holds_commits_its_stock_unchanged_by_that(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=2)

        commit_order_sale(order)

        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 8)
        self.assertFalse(StockReservation.objects.exists())

    def test_the_sale_guard_covers_exactly_the_captured_payment_values(self):
        # A hand-written oracle, not a recomputation: an expected value derived from the constant under
        # test agrees with a wrong constant from both sides, and this fails when the machine grows.
        self.assertEqual(
            CAPTURED_SALE_PAYMENT_STATUSES,
            {"captured", "partially_refunded", "refunded"},
        )
        self.assertNotIn("refunded", CAPTURED_MONEY_PAYMENT_STATUSES)
        self.assertIn("refunded", CAPTURED_SALE_PAYMENT_STATUSES)

    def test_two_lines_for_one_product_cannot_oversell_it(self):
        # Coverage measures lines executed, not states reasoned about: one line per product passes every
        # normal-shape test while two lines of 2 still sell a stock of 3.
        order = self.make_pending_order()
        product = self.make_product(name="Twin Lines", stock=3)
        self.add_item(order, product=product, quantity=2)
        self.add_item(order, product=product, quantity=2)

        with self.assertRaises(StockUnavailable) as caught:
            commit_order_sale(order)

        self.assertEqual(caught.exception.product_id, product.id)
        self.assertEqual(caught.exception.requested, 4)
        self.assertEqual(caught.exception.available, 3)
        product.refresh_from_db()
        self.assertEqual(product.stock, 3)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_two_lines_for_one_product_that_is_in_stock_sell_the_sum(self):
        order = self.make_pending_order()
        product = self.make_product(name="Twin Lines In Stock", stock=5)
        self.add_item(order, product=product, quantity=2)
        self.add_item(order, product=product, quantity=2)

        commit_order_sale(order)

        product.refresh_from_db()
        self.assertEqual(product.variants.get().stock, 1)
        # Post-flip the twin lines group into one variant-keyed movement.
        self.assertEqual(StockMovement.objects.count(), 1)
        movement = StockMovement.objects.get()
        self.assertEqual(movement.delta, -4)
        self.assertEqual(movement.stock_after, 1)
        self.assertEqual(movement.variant_id, product.variants.get().id)

    def test_the_service_locks_products_in_ascending_order(self):
        # Deadlock avoidance: ONE total order over the lock set (products first, coupon second) stops
        # two carts naming the same products in different orders from deadlocking.
        order = self.make_pending_order()
        self.add_item(order, quantity=1)
        self.add_item(order, quantity=1)

        with _LockedReadRecorder() as recorded:
            commit_order_sale(order)

        product_locks = recorded.for_table(Product._meta.db_table)
        self.assertEqual(
            len(product_locks),
            1,
            f"expected one locked product read: {product_locks}",
        )
        self.assertEqual(product_locks[0], ("id",))

    def test_the_service_locks_the_order_row_it_decides_on(self):
        # The idempotency guard reads committed payment state, so the Order row must be locked while
        # that read happens, or two writers can both read "not captured" and both decrement.
        order = self.make_pending_order()
        self.add_item(order, quantity=1)

        with _LockedReadRecorder() as recorded:
            commit_order_sale(order)

        order_locks = recorded.for_table(Order._meta.db_table)
        self.assertEqual(
            len(order_locks), 1, f"expected one locked order read: {order_locks}"
        )


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class RefundCaptureOverlapRaceTests(TransactionTestCase):
    """Devin #299: a refund delivery overlapping the capture bind.

    The refund handler looks its order up before the capture has committed
    the payment reference (finds none) and commits after the capture's
    in-transaction reconcile has already run. Left unhealed, the refund event
    stays bare (order NULL, no Refund row) while the local balance still
    shows the pre-refund amount. Two connections and a commit ordering are
    the proof, so only PostgreSQL makes it real.
    """

    reset_sequences = True

    def setUp(self):
        cache.clear()

    def sign(self, raw_body):
        return hmac.new(
            WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()

    def deliver(self, body, event_id):
        raw = json.dumps(body).encode("utf-8")
        return self.client.post(
            WEBHOOK_URL,
            data=raw,
            content_type="application/json",
            HTTP_X_RAZORPAY_EVENT_ID=event_id,
            HTTP_X_RAZORPAY_SIGNATURE=self.sign(raw),
        )

    def _pending_order(self):
        User = get_user_model()
        buyer = User.objects.create_user(
            username="overlap-buyer", password="S3cure-Passphrase!"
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
            razorpay_order_id="order_OVERLAP",
        )
        order.order_number = f"ORD-2026-{order.pk:08d}"
        order.save(update_fields=["order_number"])
        return order

    def test_a_refund_racing_the_capture_bind_is_reconciled(self):
        if connection.vendor != "postgresql":
            self.skipTest(
                "overlap race is a two-connection commit-ordering proof; "
                "only PostgreSQL makes it real"
            )
        order = self._pending_order()
        refund_body = {
            "event": "payment.refunded",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_OVERLAP",
                        "payment_id": "pay_OVERLAP",
                        "amount": 20000,
                        "currency": "INR",
                        "status": "processed",
                    }
                }
            },
        }
        capture_body = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_OVERLAP",
                        "order_id": order.razorpay_order_id,
                        "amount": 120050,
                        "currency": "INR",
                        "status": "captured",
                    }
                }
            },
        }
        refund_in_flight = threading.Event()
        capture_delivered = threading.Event()
        errors = {}

        def run_refund():
            # The endpoint's shape: insert the delivery, apply the handler,
            # save the outcome, commit -- the commit is the window we hold.
            try:
                with transaction.atomic():
                    event = PaymentEvent.objects.create(
                        event_id="evt_OVERLAP_REFUND",
                        dedup_key=_dedup_key(refund_body),
                        event_type="payment.refunded",
                        payload=_minimised_payload(refund_body),
                    )
                    event.outcome = _apply_refunded(event, refund_body)
                    event.save(
                        update_fields=[
                            "outcome",
                            "order",
                            "amount",
                            "gateway_payment_id",
                        ]
                    )
                    refund_in_flight.set()
                    if not capture_delivered.wait(30):
                        raise AssertionError("capture delivery never completed")
            except Exception as exc:  # noqa: BLE001 - re-raised in the main thread
                errors["refund"] = exc
            finally:
                connection.close()

        thread = threading.Thread(target=run_refund)
        thread.start()
        try:
            self.assertTrue(
                refund_in_flight.wait(30), "refund never reached its commit window"
            )
            captured = self.deliver(capture_body, "evt_OVERLAP_CAPTURE")
            self.assertEqual(captured.status_code, 200)
        finally:
            capture_delivered.set()
            thread.join(30)
        self.assertFalse(thread.is_alive(), "refund thread hung")
        self.assertEqual(errors, {})

        refund_event = PaymentEvent.objects.get(event_id="evt_OVERLAP_REFUND")
        self.assertEqual(refund_event.order, order)
        self.assertEqual(refund_event.outcome, PaymentEvent.Outcome.APPLIED)
        refund = Refund.objects.get(gateway_refund_id="rfnd_OVERLAP")
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.amount, Decimal("200.00"))
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("1000.50"))

    def test_a_capture_racing_a_refund_commit_reconciles_after_commit(self):
        if connection.vendor != "postgresql":
            self.skipTest(
                "overlap race is a two-connection commit-ordering proof; "
                "only PostgreSQL makes it real"
            )
        order = self._pending_order()
        refund_body = {
            "event": "payment.refunded",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_OVERLAP",
                        "payment_id": "pay_OVERLAP",
                        "amount": 20000,
                        "currency": "INR",
                        "status": "processed",
                    }
                }
            },
        }
        capture_body = {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_OVERLAP",
                        "order_id": order.razorpay_order_id,
                        "amount": 120050,
                        "currency": "INR",
                        "status": "captured",
                    }
                }
            },
        }
        capture_in_flight = threading.Event()
        refund_committed = threading.Event()
        errors = {}

        def run_capture():
            # Mirror of the refund window above, on the binding side: the
            # capture binds and reconciles, then its commit is held until
            # the refund delivery has committed its bare row.
            try:
                with transaction.atomic():
                    event = PaymentEvent.objects.create(
                        event_id="evt_OVERLAP_CAPTURE_INFLIGHT",
                        dedup_key=_dedup_key(capture_body),
                        event_type="payment.captured",
                        payload=_minimised_payload(capture_body),
                    )
                    event.outcome = _apply_captured(event, capture_body)
                    event.save(
                        update_fields=[
                            "outcome",
                            "order",
                            "amount",
                            "gateway_payment_id",
                        ]
                    )
                    capture_in_flight.set()
                    if not refund_committed.wait(30):
                        raise AssertionError("refund delivery never completed")
            except Exception as exc:  # noqa: BLE001 - re-raised in the main thread
                errors["capture"] = exc
            finally:
                connection.close()

        thread = threading.Thread(target=run_capture)
        thread.start()
        try:
            self.assertTrue(
                capture_in_flight.wait(30), "capture never reached its commit window"
            )
            refunded = self.deliver(refund_body, "evt_OVERLAP_REFUND_LATE")
            self.assertEqual(refunded.status_code, 200)
        finally:
            refund_committed.set()
            thread.join(30)
        self.assertFalse(thread.is_alive(), "capture thread hung")
        self.assertEqual(errors, {})

        refund_event = PaymentEvent.objects.get(event_id="evt_OVERLAP_REFUND_LATE")
        self.assertEqual(refund_event.order, order)
        self.assertEqual(refund_event.outcome, PaymentEvent.Outcome.APPLIED)
        refund = Refund.objects.get(gateway_refund_id="rfnd_OVERLAP")
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.amount, Decimal("200.00"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("1000.50"))


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class BareRefundHealingTests(WebhookTestCase):
    """Devin #299: a bare refund is healed on redelivery, exactly once.

    ``_captured_order_with_bare_refund`` builds the durable aftermath of the
    overlap race without threads: the capture is already applied, and the
    refund delivery exists only as its bare event row -- exactly what the
    racing delivery committed before the fix.
    """

    REFUND_BODY = {
        "event": "payment.refunded",
        "payload": {
            "refund": {
                "entity": {
                    "id": "rfnd_HEAL",
                    "payment_id": "pay_HEAL",
                    "amount": 20000,
                    "currency": "INR",
                    "status": "processed",
                }
            }
        },
    }

    def _captured_order_with_bare_refund(self):
        order = self.make_pending_order(
            total="1200.50", gateway_order="order_HEAL", gateway_payment=None
        )
        capture_body = self.capture_event(
            order, payment_id="pay_HEAL", amount_minor=120050
        )
        captured = self.deliver(capture_body, event_id="evt_HEAL_CAPTURE")
        self.assertEqual(captured.status_code, 200)
        bare = PaymentEvent.objects.create(
            event_id="evt_HEAL_REFUND",
            dedup_key=_dedup_key(self.REFUND_BODY),
            event_type="payment.refunded",
            gateway_payment_id="pay_HEAL",
            amount=Decimal("200.00"),
            payload=_minimised_payload(self.REFUND_BODY),
            outcome=PaymentEvent.Outcome.RECORDED,
        )
        self.assertFalse(Refund.objects.exists())
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("1200.50"))
        return order, capture_body, bare

    def _assert_healed(self, order):
        self.assertEqual(
            Refund.objects.filter(gateway_refund_id="rfnd_HEAL").count(), 1
        )
        refund = Refund.objects.get(gateway_refund_id="rfnd_HEAL")
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.amount, Decimal("200.00"))
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        self.assertEqual(order.refundable_remaining, Decimal("1000.50"))

    def test_a_capture_redelivery_heals_a_bare_refund(self):
        order, capture_body, bare = self._captured_order_with_bare_refund()

        redelivery = self.deliver(capture_body, event_id="evt_HEAL_CAPTURE")

        self.assertEqual(redelivery.status_code, 200)
        self.assertEqual(redelivery.json()["status"], "duplicate")
        self._assert_healed(order)
        bare.refresh_from_db()
        self.assertEqual(bare.order, order)
        self.assertEqual(bare.outcome, PaymentEvent.Outcome.APPLIED)

    def test_the_refund_drain_heals_a_bare_refund_without_any_redelivery(self):
        # Devin #299 thread 2: the post-commit reconcile is best-effort, so
        # the committed refund event row is the durable retry -- the
        # scheduled drain books it with no provider redelivery at all.
        order, _capture_body, bare = self._captured_order_with_bare_refund()
        out = StringIO()

        call_command("drain_recorded_refunds", stdout=out)

        self._assert_healed(order)
        bare.refresh_from_db()
        self.assertEqual(bare.order, order)
        self.assertEqual(bare.outcome, PaymentEvent.Outcome.APPLIED)
        self.assertIn("booked 1", out.getvalue())
        # Idempotent second pass: the queue is empty, the ledger unchanged.
        out = StringIO()
        call_command("drain_recorded_refunds", stdout=out)
        self.assertIn("examined 0 recorded refund(s)", out.getvalue())
        self.assertEqual(
            Refund.objects.filter(gateway_refund_id="rfnd_HEAL").count(), 1
        )

    def test_the_refund_drain_counts_and_isolates_failures(self):
        # Hand-written counts: one booked, one unbound, one poison row; the
        # poison row must not stop the pass and is named in the log.
        order, _capture_body, _bare = self._captured_order_with_bare_refund()
        PaymentEvent.objects.create(
            event_id="evt_DRAIN_UNBOUND",
            dedup_key="drain-unbound",
            event_type="payment.refunded",
            outcome=PaymentEvent.Outcome.RECORDED,
            payload={},
        )
        # A refund whose payment is not bound yet counts as unbound via the
        # reconcile answer, not only via a missing payment reference.
        PaymentEvent.objects.create(
            event_id="evt_DRAIN_UNBOUND_GW",
            dedup_key="drain-unbound-gw",
            event_type="payment.refunded",
            gateway_payment_id="pay_NOORDER",
            outcome=PaymentEvent.Outcome.RECORDED,
            payload={},
        )
        # A recorded capture is not a refund delivery: the queue filter
        # must leave it alone (it is the maintenance drain's row).
        PaymentEvent.objects.create(
            event_id="evt_DRAIN_CAPTURE",
            dedup_key="drain-capture",
            event_type="payment.captured",
            gateway_payment_id="pay_CAPT",
            outcome=PaymentEvent.Outcome.RECORDED,
            payload={},
        )
        # Two poison rows: the counter accumulates, it is not pinned to one.
        for suffix in ("FAIL", "FAIL2"):
            PaymentEvent.objects.create(
                event_id=f"evt_DRAIN_{suffix}",
                dedup_key=f"drain-{suffix.lower()}",
                event_type="payment.refunded",
                gateway_payment_id=f"pay_{suffix}",
                outcome=PaymentEvent.Outcome.RECORDED,
                payload={},
            )
        from orders import recorded_refunds as recorded_module

        real = recorded_module._reconcile_bound_refunds

        def flaky(payment_id):
            if payment_id in ("pay_FAIL", "pay_FAIL2"):
                raise RuntimeError("lock timeout")
            return real(payment_id)

        out = StringIO()
        with patch.object(
            recorded_module, "_reconcile_bound_refunds", side_effect=flaky
        ):
            with self.assertLogs("orders.replay", level="ERROR") as logs:
                call_command("drain_recorded_refunds", stdout=out)

        self.assertEqual(
            out.getvalue().strip(),
            "drain_recorded_refunds: examined 5 recorded refund(s); "
            "booked 1; unbound 2; failed 2.",
        )
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [
                "recorded refund reconcile failed for event evt_DRAIN_FAIL; continuing",
                "recorded refund reconcile failed for event evt_DRAIN_FAIL2; "
                "continuing",
            ],
        )
        self._assert_healed(order)

    def test_a_replayed_refund_keeps_one_ledger_row(self):
        order, capture_body, _bare = self._captured_order_with_bare_refund()
        # The capture redelivery is the only durable trigger left: the
        # provider already got its 200 for the refund.
        self.deliver(capture_body, event_id="evt_HEAL_CAPTURE")
        self._assert_healed(order)

        replay = self.deliver(self.REFUND_BODY, event_id="evt_HEAL_REFUND")

        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json()["status"], "duplicate")
        self.assertEqual(
            Refund.objects.filter(gateway_refund_id="rfnd_HEAL").count(), 1
        )
        order.refresh_from_db()
        self.assertEqual(order.refundable_remaining, Decimal("1000.50"))
