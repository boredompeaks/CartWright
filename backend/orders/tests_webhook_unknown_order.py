"""A capture that arrives before its gateway order id is bound must still apply."""

import threading
import time
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import razorpay
from django.apps import apps
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient

from common import metrics
from common.models import AuditEvent
from ops.alerts import check_recorded_capture_backlog
from ops.pressure_collect import _backlogs, collect_load
from orders.models import Order, OrderItem, PaymentEvent
from orders.strand_healer import heal_stranded_captures
from orders.tests_strand_healer import _collection, _payment_item
from orders.tests_webhooks import WEBHOOK_SECRET, WebhookTestCase
from products.models import Product, StockMovement

GATEWAY_ORDER = "order_LATE1"


def _drain():
    call_command("drain_recorded_captures", stdout=StringIO())


class _UnknownOrderCase(WebhookTestCase):
    def _unbound(self):
        order = self.make_pending_order(gateway_order=None)
        product = self.add_item(order, quantity=2)
        self.hold_for(order, product, quantity=2)
        return order, product

    def _bind(self, order):
        Order.objects.filter(pk=order.pk).update(razorpay_order_id=GATEWAY_ORDER)
        order.refresh_from_db()

    def _body(self, order, *, created_at="now", **capture):
        body = self.capture_event(order, **capture)
        body["payload"]["payment"]["entity"]["order_id"] = GATEWAY_ORDER
        if created_at == "now":
            created_at = int(time.time())
        if created_at is not None:
            body["created_at"] = created_at
        return body

    def _assert_retry(self, response):
        self.assertEqual(response.status_code, 503, response.data)
        self.assertEqual(response["Retry-After"], "60")
        self.assertEqual(response.data["code"], "server_error")

    def _assert_sold_once(self, order, product):
        order.refresh_from_db()
        self.assertEqual(
            (order.status, order.payment_status, order.razorpay_payment_id),
            ("confirmed", "captured", "pay_TEST9"),
        )
        self.assertEqual(product.variants.get().stock, 8)
        self.assertEqual(StockMovement.objects.filter(order=order).count(), 1)

    def _not_found_audits(self):
        return AuditEvent.objects.filter(
            event_type=AuditEvent.EventType.PAYMENT_ORDER_NOT_FOUND
        ).count()


@tag("orders")
class UnknownOrderReplayTests(_UnknownOrderCase):
    def test_redelivery_after_the_bind_applies_the_capture_once(self):
        order, product = self._unbound()
        body = self._body(order)

        self._assert_retry(self.deliver(body))
        self._assert_retry(self.deliver(body))
        self._bind(order)
        response = self.deliver(body)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "duplicate")
        self._assert_sold_once(order, product)
        self.assertEqual(self.deliver(body).status_code, 200)
        self._assert_sold_once(order, product)
        self.assertEqual(self._not_found_audits(), 1)
        self.assertEqual(
            PaymentEvent.objects.get().outcome, PaymentEvent.Outcome.APPLIED
        )

    @override_settings(STRAND_HEAL_MIN_AGE_SECONDS=0)
    def test_healer_applies_the_capture_without_a_redelivery(self):
        order, product = self._unbound()
        self._assert_retry(self.deliver(self._body(order)))
        self._bind(order)
        self.razorpay_mock().order.payments.return_value = _collection(
            _payment_item(payment_id="pay_TEST9", order_id=GATEWAY_ORDER)
        )

        summary = heal_stranded_captures()

        self.assertEqual((summary.sold, summary.unresolved), (1, 0))
        self._assert_sold_once(order, product)
        self.assertEqual(PaymentEvent.objects.count(), 1)

    def test_scheduled_drain_applies_it_after_the_window(self):
        order, product = self._unbound()
        response = self.deliver(self._body(order, created_at=int(time.time()) - 3600))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["outcome"], "recorded")
        self._bind(order)

        _drain()

        self._assert_sold_once(order, product)

    def test_redelivery_after_the_window_answers_200_and_stays_replayable(self):
        order, product = self._unbound()
        start = timezone.now()
        body = self._body(order, created_at=int(start.timestamp()))
        self._assert_retry(self.deliver(body))

        with patch.object(timezone, "now", return_value=start + timedelta(seconds=901)):
            response = self.deliver(body)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "duplicate")
        event = PaymentEvent.objects.get()
        self.assertEqual((event.outcome, event.order), ("recorded", None))
        self._bind(order)
        _drain()
        self._assert_sold_once(order, product)

    @override_settings(ALERT_RECIPIENTS="staff@x.com")
    def test_an_order_unknown_for_ever_is_audited_once_and_never_queued(self):
        order, _product = self._unbound()
        body = self._body(order, created_at=int(time.time()) - 3600)
        for _ in range(3):
            self.assertEqual(self.deliver(body).status_code, 200)
        # A settled capture is not waiting for anything.
        PaymentEvent.objects.create(
            event_id="evt_SETTLED",
            event_type="payment.captured",
            payload={},
            outcome=PaymentEvent.Outcome.REFUSED,
        )
        PaymentEvent.objects.update(created_at=timezone.now() - timedelta(days=400))

        _drain()

        self.assertEqual(self._not_found_audits(), 1)
        self.assertEqual(PaymentEvent.replayable_captures().count(), 0)
        self.assertFalse(check_recorded_capture_backlog())
        self.assertEqual(len(mail.outbox), 0)
        now = timezone.now()
        self.assertEqual(_backlogs(now)["payment_events"].count(), 0)
        collect_load()
        self.assertEqual(
            metrics.BACKLOG_WAITING.labels("payment_events")._value.get(), 1
        )
        call_command("purge_payment_events", days=30, stdout=StringIO())
        self.assertEqual(PaymentEvent.objects.count(), 0)

    @override_settings(ALERT_RECIPIENTS="staff@x.com")
    def test_a_bound_row_is_queued_alerted_and_kept_by_retention(self):
        order, _product = self._unbound()
        self.deliver(self._body(order, created_at=None))
        PaymentEvent.objects.update(created_at=timezone.now() - timedelta(days=400))
        self._bind(order)

        self.assertTrue(check_recorded_capture_backlog())
        call_command("purge_payment_events", days=30, stdout=StringIO())
        self.assertEqual(PaymentEvent.objects.count(), 1)

    def test_a_late_bound_capture_blocks_cancelling_its_order(self):
        order, _product = self._unbound()
        self.deliver(self._body(order))
        self.assertFalse(order.has_queued_capture())
        PaymentEvent.objects.create(
            event_id="evt_NO_CLAIM", event_type="payment.captured", payload={}
        )
        self.assertFalse(order.has_queued_capture())

        self._bind(order)

        self.assertTrue(order.has_queued_capture())

    def test_window_edges_allow_for_clock_skew(self):
        order, _product = self._unbound()
        start = timezone.now().replace(microsecond=0)
        now = int(start.timestamp())
        cases = [
            (now - 899, 503),
            (now - 900, 200),
            (now + 899, 503),
            (now + 900, 200),
            (None, 200),
            (str(now), 200),
            (float(now), 200),
            (True, 200),
            (10**400, 200),
        ]
        with patch.object(timezone, "now", return_value=start):
            for index, (created_at, expected) in enumerate(cases):
                with self.subTest(created_at=created_at):
                    body = self._body(
                        order, created_at=created_at, payment_id=f"pay_{index}"
                    )
                    response = self.deliver(body, event_id=f"evt_{index}")
                    self.assertEqual(response.status_code, expected)

    def test_an_uncaptured_entity_for_an_unknown_order_stays_refused(self):
        order, _product = self._unbound()

        response = self.deliver(self._body(order, status="authorized"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["outcome"], "refused")

    def test_a_refusal_on_a_known_order_is_still_terminal(self):
        order, product = self._unbound()
        self._bind(order)
        body = self._body(order, amount_minor=1)

        response = self.deliver(body)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["outcome"], "refused")
        self.assertEqual(self.deliver(body).data["status"], "duplicate")
        self.assertEqual(product.variants.get().stock, 10)

    def test_a_young_maintenance_deferral_or_bare_refund_is_not_asked_to_retry(self):
        order, _product = self._unbound()
        self._bind(order)
        row = apps.get_model("ops", "SiteSettings").load()
        row.maintenance_mode = True
        row.save()
        deferred = self.deliver(self._body(order))
        refund = {
            "event": "payment.refunded",
            "created_at": int(time.time()),
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_1",
                        "payment_id": "pay_NOBODY",
                        "amount": 100,
                        "currency": "INR",
                    }
                }
            },
        }

        bare = self.deliver(refund, event_id="evt_REFUND")

        self.assertEqual((deferred.status_code, bare.status_code), (200, 200))
        # A known order stays queued even if it is later given a new gateway id.
        Order.objects.filter(pk=order.pk).update(razorpay_order_id="order_NEW")
        self.assertEqual(PaymentEvent.replayable_captures().count(), 1)

    def test_a_bad_signature_is_still_400(self):
        order, _product = self._unbound()

        response = self.deliver(self._body(order), signature="0" * 64)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(PaymentEvent.objects.count(), 0)


@tag("orders")
@override_settings(STRAND_HEAL_MIN_AGE_SECONDS=0)
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class UnknownOrderRaceTests(TransactionTestCase):
    """Redelivery, healer, drain and browser verify race one waiting capture."""

    reset_sequences = True
    sign = WebhookTestCase.sign
    deliver = WebhookTestCase.deliver

    def setUp(self):
        cache.clear()
        self.buyer = User.objects.create_user(
            username="late-buyer", password="S3cure-Passphrase!"
        )
        self.product = Product.objects.create(
            name="Late Cartwright",
            description="",
            price=Decimal("600.25"),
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
        record = _payment_item(payment_id="pay_TEST9", order_id=GATEWAY_ORDER)
        patcher = patch.object(razorpay, "Client")
        gateway = patcher.start().return_value
        self.addCleanup(patcher.stop)
        gateway.order.payments.return_value = _collection(record)
        gateway.payment.fetch.return_value = record
        gateway.utility.verify_payment_signature.return_value = None

    def test_exactly_one_capture_and_one_stock_decrement(self):
        if connection.vendor != "postgresql":
            self.skipTest("row-lock race; only PostgreSQL makes it real")
        body = {
            "event": "payment.captured",
            "created_at": int(time.time()),
            "payload": {
                "payment": {
                    "entity": _payment_item(
                        payment_id="pay_TEST9", order_id=GATEWAY_ORDER
                    )
                }
            },
        }
        self.client = APIClient()
        self.assertEqual(self.deliver(body).status_code, 503)
        Order.objects.filter(pk=self.order.pk).update(razorpay_order_id=GATEWAY_ORDER)

        def verify():
            client = APIClient()
            client.force_authenticate(self.buyer)
            return client.post(
                "/api/v1/store/orders/payment/verify/",
                {
                    "order_id": self.order.pk,
                    "razorpay_order_id": GATEWAY_ORDER,
                    "razorpay_payment_id": "pay_TEST9",
                    "razorpay_signature": "sig",
                },
                format="json",
            ).status_code

        writers = {
            "redelivery": lambda: self.deliver(body).status_code,
            "healer": lambda: heal_stranded_captures().failed,
            "drain": _drain,
            "verify": verify,
        }
        barrier = threading.Barrier(len(writers))
        results, errors = {}, {}

        def run(name, writer):
            try:
                barrier.wait(timeout=15)
                results[name] = writer()
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors[name] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=item) for item in writers.items()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, {})
        self.assertEqual((results["redelivery"], results["healer"]), (200, 0))
        self.assertIn(results["verify"], (200, 400))
        self.order.refresh_from_db()
        self.assertEqual(
            (self.order.status, self.order.payment_status), ("confirmed", "captured")
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 8)
        self.assertEqual(StockMovement.objects.filter(order=self.order).count(), 1)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_PAID
            ).count(),
            1,
        )
