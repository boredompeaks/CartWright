"""Held-capture auto-refund subscriber (flag default OFF).

Invariant: flag ON -> durable intent reserved DB-only in the hook (ZERO
provider calls in the request path), one Celery task enqueued; the worker
settles exactly one provider refund for the held amount. Replays, task
retries, and stranded intents collapse onto the same keyed row.
Literals: fixture order totals 1200.50 INR (120050 minor), pay_TEST9.
"""

import hashlib
import hmac
import json
import threading
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings as dj_settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings, tag
from django.utils import timezone

from common.testing import refund_answer
from orders import held_auto_refund, held_refund_worker, lifecycle
from orders import tasks as held_tasks
from orders.held_auto_refund import (
    _reserve_held_intent,
    auto_refund_held_capture,
    reconcile_held_capture_refunds,
    reconcile_held_intent,
    register,
)
from orders.held_refund_worker import (
    _narrow_refused_intent,
    execute_held_capture_refund,
)
from orders.lifecycle import LifecycleEvent
from orders.models import Order, PaymentEvent, Refund
from orders.provider import (
    ProviderRefundNotFound,
    ProviderRefundRefused,
    ProviderUnavailable,
    RefundRecord,
)
from orders.refunds import execute_reserved_refund, issue_refund, reserve_refund
from orders.refunds import gateway as refund_gateway
from orders.refunds import settlement as refund_settlement
from orders.state import precondition_failures
from orders.tests_webhooks import WEBHOOK_SECRET, WEBHOOK_URL, WebhookTestCase
from orders.webhooks import _reconcile_bound_refunds
from products.models import Product
from tests.test_encrypted_field import (
    _NON_DEBUG_ENV,
    BOOT_KEY,
    run_settings_boot,
)

HELD = "payment.capture_held"


def _event(order_pk, gateway="pay_TEST9", amount_minor=120050):
    return LifecycleEvent(HELD, order_pk, gateway, amount_minor, "verify_stock")


class CountingAdapter:
    """Provider-adapter fake counting every call.

    ``create_refund`` dedupes by provider idempotency key like a real
    gateway: re-presenting a key returns the first refund id, never a
    second. Modes: ``ok``, ``refuse`` (definitive), ``ambiguous_once``
    (first attempt per key times out), ``create_then_ambiguous`` (money
    recorded provider-side, then the response is lost).
    """

    calls = []
    created = {}
    amounts = {}
    attempted = set()
    mode = "ok"
    fetch_record = None
    on_create = None  # mid-flight interleaving hook
    stall_entered = threading.Event()
    stall_release = threading.Event()

    @classmethod
    def reset(cls):
        cls.calls = []
        cls.created = {}
        cls.amounts = {}
        cls.attempted = set()
        cls.mode = "ok"
        cls.fetch_record = None
        cls.on_create = None
        cls.stall_entered = threading.Event()
        cls.stall_release = threading.Event()

    def verify_payment_signature(self, payload):
        type(self).calls.append(("verify_payment_signature", payload))

    def fetch_payment_record(self, payment_id):
        type(self).calls.append(("fetch_payment_record", payment_id))
        raise ProviderRefundNotFound(payment_id)

    def create_order_intent(self, amount_minor, currency, receipt):
        type(self).calls.append(
            ("create_order_intent", amount_minor, currency, receipt)
        )
        return "order_COUNT1"

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        type(self).calls.append(
            ("create_refund", payment_id, amount_minor, idempotency_key)
        )
        if type(self).mode == "refuse":
            raise ProviderRefundRefused("provider says no")
        # Modes: ambiguous_always (bounded-cycle pin),
        # stall_first (claim-exclusivity interleaving pin).
        if idempotency_key in type(self).created:
            if type(self).mode == "ambiguous_always":
                raise ProviderUnavailable("gateway timeout always")
            return refund_answer(type(self).created[idempotency_key])
        refund_id = f"rfnd_COUNT{len(type(self).created) + 1}"
        type(self).created[idempotency_key] = refund_id
        type(self).amounts[refund_id] = amount_minor
        if type(self).on_create is not None:
            type(self).on_create(payment_id, amount_minor, idempotency_key)
        if type(self).mode == "ambiguous_always":
            raise ProviderUnavailable("gateway timeout always")
        if type(self).mode == "stall_first" and (
            idempotency_key not in type(self).attempted
        ):
            type(self).attempted.add(idempotency_key)
            type(self).stall_entered.set()
            type(self).stall_release.wait(timeout=15)
        if type(self).mode == "create_then_ambiguous" and (
            idempotency_key not in type(self).attempted
        ):
            type(self).attempted.add(idempotency_key)
            raise ProviderUnavailable("response lost after create")
        if type(self).mode == "ambiguous_once" and (
            idempotency_key not in type(self).attempted
        ):
            type(self).attempted.add(idempotency_key)
            raise ProviderUnavailable("gateway timeout")
        return refund_answer(refund_id)

    def list_refunds_for_payment(self, payment_id):
        return []  # a listing that has not caught up: the key must dedupe

    def fetch_refund(self, payment_id, refund_id):
        type(self).calls.append(("fetch_refund", payment_id, refund_id))
        if type(self).fetch_record is not None:
            return type(self).fetch_record
        if refund_id in type(self).amounts:
            return RefundRecord(
                refund_id,
                payment_id,
                type(self).amounts[refund_id],
                "INR",
                "processed",
                {},
            )
        raise ProviderRefundNotFound(refund_id)

    def verify_webhook_signature(self, raw_body, signature):
        type(self).calls.append(("verify_webhook_signature", raw_body, signature))
        return True

    @classmethod
    def create_calls(cls):
        return [c for c in cls.calls if c[0] == "create_refund"]


COUNTING_ADAPTER = f"{__name__}.CountingAdapter"


@tag("orders")
class SettingsDefaultTests(SimpleTestCase):
    def test_flag_default_is_false(self):
        self.assertIs(dj_settings.PAYMENT_HELD_CAPTURE_AUTO_REFUND, False)

    def test_env_var_turns_the_flag_on(self):
        # A fresh boot, so a misspelt env name in settings reads as still off.
        result = run_settings_boot(
            {
                **_NON_DEBUG_ENV,
                "TOTP_ENCRYPTION_KEY": BOOT_KEY,
                "PAYMENT_HELD_CAPTURE_AUTO_REFUND": "true",
            },
            "import config.settings as s; print(s.PAYMENT_HELD_CAPTURE_AUTO_REFUND)",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "True")

    def test_env_example_documents_the_flag_default_false(self):
        # Documented in either template: essentials in .env.example, the
        # optional flags in the override-only .env.reference.
        base = Path(dj_settings.BASE_DIR)
        text = "\n".join(
            (base / name).read_text(encoding="utf-8")
            for name in (".env.example", ".env.reference")
        )
        self.assertIn("PAYMENT_HELD_CAPTURE_AUTO_REFUND=false", text)


@tag("orders")
class RegistrationTests(WebhookTestCase):
    def test_ready_registers_subscriber_under_literal_event(self):
        from django.apps import apps

        saved = {event: list(hooks) for event, hooks in lifecycle._HOOKS.items()}

        def restore():
            lifecycle._HOOKS.clear()
            lifecycle._HOOKS.update(saved)

        lifecycle._HOOKS.clear()
        self.addCleanup(restore)
        apps.get_app_config("orders").ready()
        self.assertEqual(lifecycle.hooks_for(HELD), (auto_refund_held_capture,))
        register()  # idempotent: registry dedupes per (event, hook)
        self.assertEqual(lifecycle.hooks_for(HELD), (auto_refund_held_capture,))


@tag("orders")
class MovedWorkerReExportTests(SimpleTestCase):
    def test_old_path_re_exports_the_worker_objects(self):
        # conventions.md:7-8 -- a move keeps the old path importable, bound
        # to the same objects, until the shim is deliberately removed.
        self.assertIs(
            held_auto_refund.execute_held_capture_refund,
            held_refund_worker.execute_held_capture_refund,
        )
        self.assertIs(
            held_auto_refund._narrow_refused_intent,
            held_refund_worker._narrow_refused_intent,
        )
        self.assertIs(held_auto_refund.SOURCE, held_refund_worker.SOURCE)


@tag("orders")
class BeatWiringTests(SimpleTestCase):
    def test_both_task_names_and_beat_entry_are_pinned(self):
        self.assertEqual(
            held_tasks.issue_held_capture_refund.name,
            "orders.tasks.issue_held_capture_refund",
        )
        self.assertEqual(
            held_tasks.reconcile_held_capture_refunds.name,
            "orders.tasks.reconcile_held_capture_refunds",
        )
        entry = dj_settings.CELERY_BEAT_EXTRA_SCHEDULE["reconcile_held_capture_refunds"]
        self.assertEqual(entry["task"], "orders.tasks.reconcile_held_capture_refunds")
        self.assertEqual(entry["schedule"].run_every.total_seconds(), 60)

    def test_refund_drain_task_and_beat_entry_are_pinned(self):
        # The recorded refund event is the durable retry.
        self.assertEqual(
            held_tasks.drain_recorded_refunds.name,
            "orders.tasks.drain_recorded_refunds",
        )
        entry = dj_settings.CELERY_BEAT_EXTRA_SCHEDULE["drain_recorded_refunds"]
        self.assertEqual(entry["task"], "orders.tasks.drain_recorded_refunds")
        self.assertEqual(entry["schedule"].run_every.total_seconds(), 60)


@tag("orders")
class HeldAutoRefundTests(WebhookTestCase):
    def setUp(self):
        super().setUp()
        register()
        CountingAdapter.reset()
        self.enqueued = []

    def _capture_enqueue(self):
        return patch.object(
            held_tasks.issue_held_capture_refund,
            "delay",
            side_effect=lambda *args: self.enqueued.append(args),
        )

    def _drain(self, order_pk, gateway="pay_TEST9"):
        held_tasks.issue_held_capture_refund(order_pk, gateway)

    def _stock_held_via_verify(self, *, flag=True):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        self.hold_for(order, product, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        self.api_login()
        client_mock = self.razorpay_mock(order_id=order.razorpay_order_id)
        client_mock.refund.create.return_value = {
            "id": "rfnd_AUTO1",
            "status": "processed",
        }
        with self._capture_enqueue():
            with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=flag):
                with self.captureOnCommitCallbacks(execute=True):
                    res = self._verify(order)
        self.assertEqual(res.status_code, 409, res.data)
        return order, client_mock

    def test_flag_off_zero_enqueue_zero_provider_calls_state_unchanged(self):
        order, client_mock = self._stock_held_via_verify(flag=False)
        self.assertEqual(self.enqueued, [])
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
        with self._capture_enqueue():
            with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=False):
                auto_refund_held_capture(_event(order.pk))
        self.assertEqual(self.enqueued, [])
        client_mock.refund.create.assert_not_called()
        self.assertEqual(Refund.objects.count(), before)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNone(order.refunded_at)

    def test_flag_on_request_path_zero_provider_then_worker_settles_one(self):
        settled_seen = []
        lifecycle.register_lifecycle_hook("refund.settled", settled_seen.append)
        order, client_mock = self._stock_held_via_verify(flag=True)
        # Request path: intent reserved, task enqueued, ZERO provider calls.
        client_mock.refund.create.assert_not_called()
        self.assertEqual(self.enqueued, [(order.pk, "pay_TEST9")])
        self.assertEqual(settled_seen, [])
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.status, Refund.Status.PENDING)
        self.assertEqual(refund.amount, Decimal("1200.50"))
        self.assertEqual(refund.idempotency_key, f"held-capture-{order.pk}-pay_TEST9")
        self.assertIsNotNone(refund.reserved_until)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertIsNone(order.refunded_at)
        # Worker drain: exactly one create, PROCESSED, refunded, not shippable.
        with self.captureOnCommitCallbacks(execute=True):
            self._drain(order.pk)
        self.assertEqual(len(settled_seen), 1)
        self.assertEqual(settled_seen[0].event, "refund.settled")
        self.assertEqual(settled_seen[0].order_pk, order.pk)
        self.assertEqual(settled_seen[0].gateway_payment_id, "pay_TEST9")
        self.assertEqual(settled_seen[0].amount_minor, 120050)
        self.assertEqual(settled_seen[0].source, "held_capture_auto_refund")
        client_mock.refund.create.assert_called_once_with(
            {
                "payment_id": "pay_TEST9",
                "amount": 120050,
                "notes": {"refund_attempt": f"refund-{refund.pk}-order-{order.pk}"},
            },
            headers={"X-Refund-Idempotency": f"refund-{refund.pk}-order-{order.pk}"},
            timeout=10,
        )
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_AUTO1")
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

    def test_flag_on_amount_is_remaining_and_hook_makes_zero_adapter_calls(self):
        # Event amount_minor disagrees with the order total; the reserved
        # remaining balance is authoritative and the hook makes zero provider calls.
        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk, amount_minor=1))
            self.assertEqual(CountingAdapter.calls, [])
            self.assertEqual(self.enqueued, [(order.pk, "pay_TEST9")])
            self._drain(order.pk)
        refund = Refund.objects.get(order=order)
        provider_key = f"refund-{refund.pk}-order-{order.pk}"
        self.assertEqual(
            CountingAdapter.create_calls(),
            [("create_refund", "pay_TEST9", 120050, provider_key)],
        )
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_duplicate_emit_and_replayed_task_never_double_refund(self):
        order, client_mock = self._stock_held_via_verify(flag=True)
        # Duplicate emit while PENDING: no second intent, no second task,
        # and no CRITICAL log (an in-progress refusal is benign).
        with self._capture_enqueue():
            with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
                with self.assertNoLogs("orders.held_auto_refund", level="CRITICAL"):
                    auto_refund_held_capture(_event(order.pk))
        self.assertEqual(self.enqueued, [(order.pk, "pay_TEST9")])
        self.assertEqual(Refund.objects.count(), 1)
        self._drain(order.pk)
        # Duplicate emit + replayed task after settle: still one create.
        with self.assertNoLogs("orders.held_auto_refund", level="CRITICAL"):
            with self._capture_enqueue():
                with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
                    auto_refund_held_capture(_event(order.pk))
            self._drain(order.pk)
        self.assertTrue(_reserve_held_intent(order.pk, "pay_TEST9").replayed)
        self.assertEqual(client_mock.refund.create.call_count, 1)
        self.assertEqual(Refund.objects.count(), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_the_row_derived_key_replays_a_row_recorded_under_other_wording(self):
        order, _client_mock = self._stock_held_via_verify(flag=True)
        self._drain(order.pk)
        Refund.objects.filter(order=order).update(reason="Earlier wording")

        self.assertTrue(_reserve_held_intent(order.pk, "pay_TEST9").replayed)

    def test_provider_refusal_loud_no_half_state_retry_succeeds(self):
        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            CountingAdapter.mode = "refuse"
            with self.assertLogs("orders.held_auto_refund", level="CRITICAL") as logs:
                self._drain(order.pk)
            self.assertEqual(
                logs.output,
                [
                    "CRITICAL:orders.held_auto_refund:Held-capture auto-refund "
                    f"gateway failure for order {order.pk} (payment pay_TEST9): "
                    "RefundGatewayRefused: provider says no"
                ],
            )
            refund = Refund.objects.get(order=order)
            self.assertEqual(refund.status, Refund.Status.FAILED)
            self.assertEqual(refund.failure_code, Refund.FailureCode.PROVIDER_REFUSED)
            self.assertEqual(refund.amount, Decimal("1200.50"))
            order.refresh_from_db()
            self.assertEqual(order.payment_status, "captured")
            self.assertIsNone(order.refunded_at)
            # Re-emit reserves the FAILED row in place and re-enqueues.
            CountingAdapter.mode = "ok"
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            self._drain(order.pk)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(len(CountingAdapter.create_calls()), 2)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_a_failed_intent_still_retries_after_its_reason_text_changes(self):
        order = self._stamped_held_order("pay_REWORD1", "held-reworded")
        row = Refund.objects.create(
            order=order,
            amount=order.total_amount,
            reason="Wording from an earlier release",
            idempotency_key=f"held-capture-{order.pk}-pay_REWORD1",
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
        )
        adapter = CountingAdapter()

        with patch.object(refund_gateway, "get_provider_adapter", return_value=adapter):
            execute_held_capture_refund(order.pk, "pay_REWORD1")

        row.refresh_from_db()
        self.assertEqual(row.status, Refund.Status.PROCESSED)

    def test_exhausted_balance_refused_loud_no_second_provider_call(self):
        order, client_mock = self._stock_held_via_verify(flag=True)
        self._drain(order.pk)
        with self._capture_enqueue():
            with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
                with self.assertLogs(
                    "orders.held_auto_refund", level="CRITICAL"
                ) as logs:
                    auto_refund_held_capture(_event(order.pk, gateway="pay_OTHER9"))
        self.assertEqual(
            logs.output,
            [
                "CRITICAL:orders.held_auto_refund:Held-capture auto-refund "
                f"refused for order {order.pk} (payment pay_OTHER9): "
                "Order has no refundable balance left [conflict]"
            ],
        )
        self.assertEqual(self.enqueued, [(order.pk, "pay_TEST9")])
        self.assertEqual(client_mock.refund.create.call_count, 1)
        self.assertEqual(Refund.objects.count(), 1)

    def test_transition_refused_capture_binds_held_and_auto_refunds(self):
        # A capture refused by the transition machine (cancelled order,
        # maintenance off) sets the held stamp, keyed intent and one enqueue.
        order = self.make_pending_order()
        order.status = "cancelled"
        order.cancelled_at = order.created_at
        order.save(update_fields=["status", "cancelled_at"])

        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self._capture_enqueue():
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.deliver(
                        self.capture_event(order), event_id="evt_G4_AUTOREFUND"
                    )

        self.assertEqual(response.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancelled")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, "pay_TEST9")
        self.assertIsNotNone(order.held_for_refund_at)
        intent = Refund.objects.get(
            order=order, idempotency_key=f"held-capture-{order.pk}-pay_TEST9"
        )
        self.assertEqual(intent.status, Refund.Status.PENDING)
        self.assertEqual(intent.amount, Decimal("1200.50"))
        self.assertEqual(self.enqueued, [(order.pk, "pay_TEST9")])

    def test_reconcile_failure_defers_dispatch_and_the_heal_tick_recovers(self):
        # An unprovable balance reserves nothing; the stamped order is durable
        # intent and the 60s heal tick reconciles then reserves it.
        from io import StringIO

        from orders import held_auto_refund

        order, client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self._capture_enqueue():
                with patch.object(
                    held_auto_refund,
                    "_reserve_held_intent",
                    side_effect=RuntimeError("lock timeout"),
                ):
                    with self.assertLogs(
                        "orders.held_auto_refund", level="CRITICAL"
                    ) as logs:
                        auto_refund_held_capture(_event(order.pk))
                self.assertIn("deferred", logs.output[0])
                self.assertEqual(self.enqueued, [])
                self.assertEqual(Refund.objects.count(), 0)
                client_mock.refund.create.assert_not_called()

                call_command("reconcile_held_capture_refunds", stdout=StringIO())

        self.assertEqual(self.enqueued, [(order.pk, "pay_TEST9")])
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.status, Refund.Status.PENDING)
        self.assertEqual(refund.amount, Decimal("1200.50"))

    def _stamped_held_order(
        self, gateway, username, total="500.00", payment_status="captured"
    ):
        user = get_user_model().objects.create_user(
            username, f"{username}@example.com", "S3cure-Passphrase!"
        )
        return Order.objects.create(
            user=user,
            full_name="Held Buyer",
            phone="9876543210",
            address="12 Heal Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal(total),
            payment_status=payment_status,
            razorpay_payment_id=gateway,
            razorpay_order_id=f"order_{gateway}",
            paid_at=timezone.now(),
            held_for_refund_at=timezone.now(),
        )

    def test_heal_sweep_continues_past_existing_refused_and_replayed_rows(self):
        # One pass must reach every stamped order: an existing intent, a
        # refusal and a replay each continue, never break, the sweep.
        from io import StringIO

        from orders import held_auto_refund
        from orders.refunds import RefundRefused

        existing = self._stamped_held_order("pay_HAS1", "held-has")
        refused = self._stamped_held_order("pay_REF1", "held-refused")
        inprogress = self._stamped_held_order("pay_INP1", "held-in-progress")
        replayed = self._stamped_held_order("pay_REP1", "held-replayed")
        heals = self._stamped_held_order("pay_NEW1", "held-heals")
        heals2 = self._stamped_held_order("pay_NEW3", "held-heals3")
        Refund.objects.create(
            order=existing,
            amount=Decimal("500.00"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PENDING,
            idempotency_key=f"held-capture-{existing.pk}-pay_HAS1",
            reserved_until=timezone.now() + timedelta(hours=1),
        )
        real = held_auto_refund._reserve_held_intent
        calls = []

        def fake(order_pk, gateway):
            calls.append((order_pk, gateway))
            if order_pk == refused.pk:
                raise RefundRefused("boom", code="conflict")
            if order_pk == inprogress.pk:
                raise RefundRefused(
                    "A refund with this idempotency key is already in progress",
                    code="conflict",
                )
            if order_pk == replayed.pk:
                return SimpleNamespace(replayed=True)
            return real(order_pk, gateway)

        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with patch.object(
                held_auto_refund, "_reserve_held_intent", side_effect=fake
            ):
                with self._capture_enqueue():
                    with self.assertLogs(
                        "orders.held_auto_refund", level="CRITICAL"
                    ) as logs:
                        out = StringIO()
                        call_command("reconcile_held_capture_refunds", stdout=out)

        self.assertEqual(
            calls,
            [
                (refused.pk, "pay_REF1"),
                (inprogress.pk, "pay_INP1"),
                (replayed.pk, "pay_REP1"),
                (heals.pk, "pay_NEW1"),
                (heals2.pk, "pay_NEW3"),
            ],
        )
        # Two healing rows count two, so the tally accumulates.
        self.assertIn("reconciled 2 held-capture auto-refund intent(s)", out.getvalue())
        self.assertTrue(Refund.objects.filter(order=heals).exists())
        self.assertEqual(
            self.enqueued, [(heals.pk, "pay_NEW1"), (heals2.pk, "pay_NEW3")]
        )
        self.assertEqual(
            logs.output,
            [
                "CRITICAL:orders.held_auto_refund:Held-capture self-heal "
                f"refused for order {refused.pk}: boom [conflict]"
            ],
        )

    def test_heal_generic_failure_logs_traceback_and_continues(self):
        from io import StringIO

        from orders import held_auto_refund

        broken = self._stamped_held_order("pay_BRK1", "held-broken")
        heals = self._stamped_held_order("pay_NEW2", "held-heals2")
        real = held_auto_refund._reserve_held_intent

        def fake(order_pk, gateway):
            if order_pk == broken.pk:
                raise RuntimeError("lock timeout")
            return real(order_pk, gateway)

        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with patch.object(
                held_auto_refund, "_reserve_held_intent", side_effect=fake
            ):
                with self._capture_enqueue():
                    with self.assertLogs(
                        "orders.held_auto_refund", level="CRITICAL"
                    ) as logs:
                        call_command(
                            "reconcile_held_capture_refunds", stdout=StringIO()
                        )

        self.assertTrue(logs.records[0].exc_info)
        self.assertEqual(
            logs.records[0].getMessage(),
            f"Held-capture self-heal failed for order {broken.pk}.",
        )
        self.assertTrue(Refund.objects.filter(order=heals).exists())
        self.assertEqual(self.enqueued, [(heals.pk, "pay_NEW2")])

    def test_heal_skips_a_fully_refunded_stamped_order(self):
        # Zero remaining is skipped silently, not attempted and refused.
        from io import StringIO

        order = self._stamped_held_order("pay_FULL1", "held-full")
        Refund.objects.create(
            order=order,
            amount=Decimal("500.00"),
            reason="Early full",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_FULL1",
        )

        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self.assertNoLogs("orders.held_auto_refund", level="CRITICAL"):
                call_command("reconcile_held_capture_refunds", stdout=StringIO())

        self.assertEqual(Refund.objects.count(), 1)

    def test_heal_skips_a_stamped_order_with_no_payment_reference(self):
        # An empty gateway reference is not a held intent candidate; the
        # sweep must not even attempt a reserve (which would log critical).
        from io import StringIO

        order = self._stamped_held_order("pay_TMP", "held-empty")
        Order.objects.filter(pk=order.pk).update(razorpay_payment_id="")
        # A stamped row whose payment dimension is not captured money is
        # equally not a held candidate: no reserve attempt, no critical log.
        self._stamped_held_order("pay_TMP2", "held-failed", payment_status="failed")

        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self.assertNoLogs("orders.held_auto_refund", level="CRITICAL"):
                call_command("reconcile_held_capture_refunds", stdout=StringIO())

        self.assertEqual(Refund.objects.count(), 0)

    def test_heal_reserves_a_held_intent_beside_an_unrelated_refund(self):
        # The existence probe is keyed: a refund under another key (an
        # early partial) must not suppress the held intent.
        from io import StringIO

        order = self._stamped_held_order("pay_OTHERKEY", "held-other-key")
        Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="Early partial",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_OTHERKEY",
        )

        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self._capture_enqueue():
                call_command("reconcile_held_capture_refunds", stdout=StringIO())

        intent = Refund.objects.get(
            order=order, idempotency_key=f"held-capture-{order.pk}-pay_OTHERKEY"
        )
        self.assertEqual(intent.amount, Decimal("400.00"))
        self.assertEqual(self.enqueued, [(order.pk, "pay_OTHERKEY")])

    def test_refused_reserve_still_commits_the_reconciled_refund(self):
        # An existing PENDING intent refuses the reserve, but the reconcile before
        # it must not roll back: the worker's claim re-admission sees the net balance.
        from orders.models import PaymentEvent
        from orders.webhooks import _minimised_payload

        order, _client_mock = self._stock_held_via_verify(flag=False)
        intent = Refund.objects.create(
            order=order,
            amount=Decimal("1200.50"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PENDING,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
            reserved_until=timezone.now() + timedelta(hours=1),
        )
        refund_body = {
            "event": "payment.refunded",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_BAREHELD",
                        "payment_id": "pay_TEST9",
                        "amount": 20000,
                        "currency": "INR",
                        "status": "processed",
                    }
                }
            },
        }
        PaymentEvent.objects.create(
            event_id="evt_BARE_HELD",
            dedup_key="bare-held-probe",
            event_type="payment.refunded",
            gateway_payment_id="pay_TEST9",
            amount=Decimal("200.00"),
            payload=_minimised_payload(refund_body),
            outcome=PaymentEvent.Outcome.RECORDED,
        )

        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self.assertLogs("orders.held_auto_refund", level="INFO") as logs:
                auto_refund_held_capture(_event(order.pk))
        self.assertIn("already in progress", logs.output[0])
        self.assertEqual(
            Refund.objects.filter(gateway_refund_id="rfnd_BAREHELD").count(), 1
        )
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "partially_refunded")
        intent.refresh_from_db()
        self.assertEqual(intent.status, Refund.Status.PENDING)

        # The worker's claim re-admission resizes the stale intent.
        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)
        intent.refresh_from_db()
        self.assertEqual(intent.status, Refund.Status.PROCESSED)
        self.assertEqual(CountingAdapter.create_calls()[0][2], 100050)

    def test_oversized_refused_intent_is_narrowed_to_the_proven_balance(self):
        # A partial refund booked after the intent was reserved leaves it oversized;
        # the definitive refusal moved no money, so the retry narrows the row first.
        from common.models import AuditEvent

        order, _client_mock = self._stock_held_via_verify(flag=False)
        Refund.objects.create(
            order=order,
            amount=Decimal("200.00"),
            reason="Early partial",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_EARLYPART",
        )
        intent = Refund.objects.create(
            order=order,
            amount=Decimal("1200.50"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
        )

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("1000.50"))
        self.assertEqual(intent.status, Refund.Status.PROCESSED)
        self.assertEqual(
            CountingAdapter.create_calls(),
            [
                (
                    "create_refund",
                    "pay_TEST9",
                    100050,
                    f"refund-{intent.pk}-order-{order.pk}",
                )
            ],
        )
        audit = AuditEvent.objects.get(event_type="payment.held_refund_narrowed")
        self.assertEqual(audit.order, order)
        self.assertEqual(audit.detail["refund_id"], intent.pk)
        self.assertEqual(audit.detail["gateway_payment_id"], "pay_TEST9")
        self.assertEqual(audit.detail["previous_amount"], "1200.50")
        self.assertEqual(audit.detail["narrowed_amount"], "1000.50")
        self.assertEqual(audit.detail["reason"], "provider_refused_oversized")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_narrowing_also_books_a_recorded_refund_before_resizing(self):
        # The narrowing path reconciles the committed bare refund too: the
        # row it reads must be the order's, not a placeholder.
        from common.models import AuditEvent
        from orders.models import PaymentEvent
        from orders.webhooks import _minimised_payload

        order, _client_mock = self._stock_held_via_verify(flag=False)
        Refund.objects.create(
            order=order,
            amount=Decimal("200.00"),
            reason="Early partial",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_EARLYPART",
        )
        refund_body = {
            "event": "payment.refunded",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_BARE2",
                        "payment_id": "pay_TEST9",
                        "amount": 10000,
                        "currency": "INR",
                        "status": "processed",
                    }
                }
            },
        }
        PaymentEvent.objects.create(
            event_id="evt_BARE2",
            dedup_key="bare2-probe",
            event_type="payment.refunded",
            gateway_payment_id="pay_TEST9",
            amount=Decimal("100.00"),
            payload=_minimised_payload(refund_body),
            outcome=PaymentEvent.Outcome.RECORDED,
        )
        intent = Refund.objects.create(
            order=order,
            amount=Decimal("1200.50"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
        )

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        intent.refresh_from_db()
        # 1200.50 - 200.00 - 100.00
        self.assertEqual(intent.amount, Decimal("900.50"))
        self.assertEqual(intent.status, Refund.Status.PROCESSED)
        self.assertEqual(CountingAdapter.create_calls()[0][2], 90050)
        self.assertTrue(Refund.objects.filter(gateway_refund_id="rfnd_BARE2").exists())
        audit = AuditEvent.objects.get(event_type="payment.held_refund_narrowed")
        self.assertEqual(audit.detail["narrowed_amount"], "900.50")

    def test_narrowing_defers_while_another_refund_reservation_is_live(self):
        # A staff refund's webhook echo can be booked while its reservation is
        # pending, so the raw remaining deducts it twice; the refused retry waits.
        from common.models import AuditEvent

        order, _client_mock = self._stock_held_via_verify(flag=False)
        echo = Refund.objects.create(
            order=order,
            amount=Decimal("200.00"),
            reason="Staff echo",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_STAFFECHO",
        )
        staff = Refund.objects.create(
            order=order,
            amount=Decimal("200.00"),
            reason="Staff attempt",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() + timedelta(minutes=5),
            idempotency_key="staff-live-reservation",
        )
        intent = Refund.objects.create(
            order=order,
            amount=Decimal("1200.50"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
        )

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        intent.refresh_from_db()
        self.assertEqual(intent.status, Refund.Status.FAILED)
        self.assertEqual(intent.amount, Decimal("1200.50"))
        self.assertEqual(CountingAdapter.create_calls(), [])
        self.assertFalse(
            AuditEvent.objects.filter(
                event_type="payment.held_refund_narrowed"
            ).exists()
        )

        # The staff attempt settles: the echo folds into it (one money), the
        # reservation is gone. The next drain sizes from the true balance.
        echo.delete()
        Refund.objects.filter(pk=staff.pk).update(
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_STAFFECHO",
            reserved_until=None,
        )
        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        intent.refresh_from_db()
        self.assertEqual(intent.status, Refund.Status.PROCESSED)
        self.assertEqual(CountingAdapter.create_calls()[0][2], 100050)

    def _legacy_null_reservation(self, order, **overrides):
        legacy = Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="Legacy attempt",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=None,
            idempotency_key="legacy-null-reservation",
            **overrides,
        )
        stale = timezone.now() - timedelta(hours=2)
        Refund.objects.filter(pk=legacy.pk).update(created_at=stale, updated_at=stale)
        return legacy

    def _refused_held_intent(self, order):
        return Refund.objects.create(
            order=order,
            amount=Decimal("1200.50"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
        )

    def test_narrowing_proceeds_past_a_legacy_null_reservation(self):
        # A NULL-reserved PENDING row is held indefinitely by the sweep; past any live
        # claim with no attempt evidence it stops deferring but still deducts remaining.
        order, _client_mock = self._stock_held_via_verify(flag=False)
        self._legacy_null_reservation(order)
        intent = self._refused_held_intent(order)

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("900.50"))
        self.assertEqual(CountingAdapter.create_calls()[0][2], 90050)

    def test_narrowing_defers_for_a_recent_null_reservation(self):
        # The fallback above is bounded: a NULL reservation inside the longest
        # possible live claim still defers.
        order, _client_mock = self._stock_held_via_verify(flag=False)
        Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="Recent legacy attempt",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=None,
            idempotency_key="recent-null-reservation",
        )
        intent = self._refused_held_intent(order)

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("1200.50"))
        self.assertEqual(CountingAdapter.create_calls(), [])

    def test_narrowing_defers_for_a_null_reservation_with_attempt_evidence(self):
        # A NULL row whose gateway outcome may have moved money keeps
        # deferring whatever its age: only attempt evidence is missing for
        # legacy rows, and reconcile_required owns its resolution.
        order, _client_mock = self._stock_held_via_verify(flag=False)
        self._legacy_null_reservation(
            order, gateway_attempted_at=timezone.now() - timedelta(hours=2)
        )
        intent = self._refused_held_intent(order)

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("1200.50"))
        self.assertEqual(CountingAdapter.create_calls(), [])

    def test_narrowing_proceeds_past_an_expired_reservation_with_attempt_evidence(self):
        # Attempt evidence only defers while reserved_until is NULL: a lapsed
        # reservation is the sweep's to settle, not this retry's to wait on.
        order, _client_mock = self._stock_held_via_verify(flag=False)
        Refund.objects.create(
            order=order,
            amount=Decimal("200.00"),
            reason="Early partial",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_EARLYPART2",
        )
        Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="Expired attempt",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() - timedelta(minutes=1),
            gateway_attempted_at=timezone.now() - timedelta(minutes=2),
            idempotency_key="expired-attempt-evidence",
        )
        intent = self._refused_held_intent(order)

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("1000.50"))

    def test_narrowing_claim_horizon_is_exactly_the_claim_lease(self):
        # The legacy-NULL fallback horizon is 2*timeout+60s: a row half a
        # second past it is not competing, while a horizon one second longer
        # would wrongly defer this retry.
        order, _client_mock = self._stock_held_via_verify(flag=False)
        legacy = self._legacy_null_reservation(order)
        Refund.objects.filter(pk=legacy.pk).update(
            updated_at=timezone.now()
            - timedelta(seconds=2 * dj_settings.RAZORPAY_TIMEOUT + 60.5)
        )
        intent = self._refused_held_intent(order)

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("900.50"))

    def test_narrowing_ignores_another_orders_live_reservation(self):
        # Only this order's reservations can make its balance unprovable.
        order, _client_mock = self._stock_held_via_verify(flag=False)
        other = self.make_pending_order(
            username="other-buyer", gateway_order="order_OTHER9"
        )
        Refund.objects.create(
            order=other,
            amount=Decimal("100.00"),
            reason="Other order attempt",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() + timedelta(minutes=5),
            idempotency_key="other-order-live-reservation",
        )
        Refund.objects.create(
            order=order,
            amount=Decimal("200.00"),
            reason="Early partial",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_EARLYPART",
        )
        intent = self._refused_held_intent(order)

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("1000.50"))

    def test_narrowing_reports_deferral_for_a_live_reservation(self):
        order, _client_mock = self._stock_held_via_verify(flag=False)
        Refund.objects.create(
            order=order,
            amount=Decimal("200.00"),
            reason="Staff attempt",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() + timedelta(minutes=5),
            idempotency_key="staff-live-reservation-log",
        )
        intent = self._refused_held_intent(order)

        with self.assertLogs("orders.held_auto_refund", level="INFO") as logs:
            narrowed = _narrow_refused_intent(intent.pk, order.pk, "pay_TEST9")

        self.assertFalse(narrowed)
        self.assertIn("narrowing deferred", logs.output[0])

    def test_narrowing_skips_a_failed_row_with_another_failure_code(self):
        # Only a definitive provider refusal is safe to resize.
        from common.models import AuditEvent

        order, _client_mock = self._stock_held_via_verify(flag=False)
        Refund.objects.create(
            order=order,
            amount=Decimal("200.00"),
            reason="Early partial",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_OTHERCODE",
        )
        refund = Refund.objects.create(
            order=order,
            amount=Decimal("1200.50"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.SETTLE_OVERDRAWN,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
        )

        _narrow_refused_intent(refund.pk, order.pk, "pay_TEST9")

        refund.refresh_from_db()
        self.assertEqual(refund.amount, Decimal("1200.50"))
        self.assertFalse(
            AuditEvent.objects.filter(
                event_type="payment.held_refund_narrowed"
            ).exists()
        )

    def test_narrowing_handles_a_one_unit_remainder(self):
        # A sub-one-currency-unit remainder is still money to send.
        order, _client_mock = self._stock_held_via_verify(flag=False)
        Refund.objects.create(
            order=order,
            amount=Decimal("1199.50"),
            reason="Early partial",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_NEARLY",
        )
        intent = Refund.objects.create(
            order=order,
            amount=Decimal("1200.50"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
        )

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("1.00"))
        self.assertEqual(intent.status, Refund.Status.PROCESSED)
        self.assertEqual(CountingAdapter.create_calls()[0][2], 100)

    def test_heal_sweep_continues_after_a_swept_row(self):
        from io import StringIO

        from orders import held_auto_refund

        swept = self._stamped_held_order("pay_SWP1", "held-swept")
        heals = self._stamped_held_order("pay_NEW4", "held-heals4")
        real = held_auto_refund._reserve_held_intent

        def fake(order_pk, gateway):
            if order_pk == swept.pk:
                raise ValueError("swept")
            return real(order_pk, gateway)

        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with patch.object(
                held_auto_refund, "_reserve_held_intent", side_effect=fake
            ):
                with self._capture_enqueue():
                    call_command("reconcile_held_capture_refunds", stdout=StringIO())

        self.assertTrue(Refund.objects.filter(order=heals).exists())
        self.assertEqual(self.enqueued, [(heals.pk, "pay_NEW4")])

    def test_narrowing_skips_an_exact_fit_intent(self):
        # amount == remaining needs no resize: no audit, straight to send.
        from common.models import AuditEvent

        order, _client_mock = self._stock_held_via_verify(flag=False)
        Refund.objects.create(
            order=order,
            amount=Decimal("200.00"),
            reason="Early partial",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_EXACTPART",
        )
        intent = Refund.objects.create(
            order=order,
            amount=Decimal("1000.50"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
        )

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        self.assertFalse(
            AuditEvent.objects.filter(
                event_type="payment.held_refund_narrowed"
            ).exists()
        )
        intent.refresh_from_db()
        self.assertEqual(intent.status, Refund.Status.PROCESSED)
        self.assertEqual(CountingAdapter.create_calls()[0][2], 100050)

    def test_narrowing_is_skipped_when_nothing_is_left(self):
        # Zero remaining is a skip, never a zero-amount narrowing.
        from common.models import AuditEvent

        order, _client_mock = self._stock_held_via_verify(flag=False)
        Refund.objects.create(
            order=order,
            amount=Decimal("1200.50"),
            reason="Early full",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_EARLYFULL",
        )
        Refund.objects.create(
            order=order,
            amount=Decimal("1200.50"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.FAILED,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
        )

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            self._drain(order.pk)

        self.assertFalse(
            AuditEvent.objects.filter(
                event_type="payment.held_refund_narrowed"
            ).exists()
        )
        self.assertEqual(CountingAdapter.create_calls(), [])

    def test_missing_order_pk_loud_no_enqueue_no_provider_call(self):
        order, client_mock = self._stock_held_via_verify(flag=False)
        with self._capture_enqueue():
            with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
                with self.assertLogs(
                    "orders.held_auto_refund", level="CRITICAL"
                ) as logs:
                    auto_refund_held_capture(_event(None))
        self.assertEqual(
            logs.output,
            [
                "CRITICAL:orders.held_auto_refund:Held-capture auto-refund: "
                "no order pk (payment pay_TEST9)."
            ],
        )
        self.assertEqual(self.enqueued, [])
        client_mock.refund.create.assert_not_called()
        self.assertEqual(Refund.objects.count(), 0)

    def test_crash_after_intent_before_enqueue_reconcile_heals(self):
        order, _client_mock = self._stock_held_via_verify(flag=False)
        # Broker down at publish time: intent durable, enqueue lost.
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with patch.object(
                held_tasks.issue_held_capture_refund,
                "delay",
                side_effect=RuntimeError("broker down"),
            ):
                with self.assertLogs(
                    "orders.held_auto_refund", level="CRITICAL"
                ) as logs:
                    auto_refund_held_capture(_event(order.pk))
            self.assertIn("enqueue failed", logs.output[0])
            self.assertEqual(CountingAdapter.calls, [])
            refund = Refund.objects.get(order=order)
            self.assertEqual(refund.status, Refund.Status.PENDING)
            # Reconcile is bounded: a live PENDING intent is never re-enqueued
            # (a worker may be in the gateway already).
            with self._capture_enqueue():
                from io import StringIO

                call_command("reconcile_held_capture_refunds", stdout=StringIO())
                self.assertEqual(self.enqueued, [])
            # Heal path: reservation lapses, sweep records the expiry, then
            # reconcile re-enqueues the swept intent for provider verification.
            Refund.objects.filter(pk=refund.pk).update(
                reserved_until=timezone.now() - timedelta(minutes=1)
            )
            call_command("sweep_refund_reservations", verbosity=0)
            refund.refresh_from_db()
            self.assertEqual(refund.status, Refund.Status.FAILED)
            self.assertEqual(
                refund.failure_code, Refund.FailureCode.RESERVATION_EXPIRED
            )
            with self._capture_enqueue():
                self.assertEqual(reconcile_held_capture_refunds(), 1)
                self.assertEqual(self.enqueued, [(order.pk, "pay_TEST9")])
            # ...and the healed task settles exactly once.
            self._drain(order.pk)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(len(CountingAdapter.create_calls()), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_task_retry_after_ambiguous_timeout_same_provider_key(self):
        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            CountingAdapter.mode = "ambiguous_once"
            with self.assertLogs("orders.held_auto_refund", level="CRITICAL"):
                self._drain(order.pk)
            refund = Refund.objects.get(order=order)
            self.assertEqual(refund.status, Refund.Status.PENDING)
            # Task retry: same row, same provider key, one effective create.
            CountingAdapter.mode = "ok"
            self._drain(order.pk)
            self._drain(order.pk)  # replayed execution is a no-op
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        calls = CountingAdapter.create_calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][3], calls[1][3])
        self.assertEqual(calls[0][3], f"refund-{refund.pk}-order-{order.pk}")
        self.assertEqual(len(CountingAdapter.created), 1)
        self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_crash_after_gateway_before_settle_heals_via_expire_reopen(self):
        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            # Provider moved the money; the response (and settle) were lost.
            CountingAdapter.mode = "create_then_ambiguous"
            with self.assertLogs("orders.held_auto_refund", level="CRITICAL"):
                self._drain(order.pk)
            refund = Refund.objects.get(order=order)
            self.assertEqual(refund.status, Refund.Status.PENDING)
            provider_id = CountingAdapter.created[
                f"refund-{refund.pk}-order-{order.pk}"
            ]
            # Reservation lapses; the existing sweep records the expiry.
            from datetime import timedelta

            Refund.objects.filter(pk=refund.pk).update(
                reserved_until=timezone.now() - timedelta(minutes=1),
                # A resend of an unanswered attempt is due.
                gateway_attempted_at=timezone.now() - timedelta(minutes=30),
            )
            call_command("sweep_refund_reservations", verbosity=0)
            refund.refresh_from_db()
            self.assertEqual(refund.status, Refund.Status.FAILED)
            # The gateway call was attempted: the sweep must not call it a
            # plain expiry, and the held reconcile still verifies it.
            self.assertEqual(refund.failure_code, Refund.FailureCode.RECONCILE_REQUIRED)
            # Reconcile re-enqueues; worker verifies clean at the provider and
            # settles the SAME row with NO new create call.
            CountingAdapter.fetch_record = RefundRecord(
                id=provider_id,
                payment_id="pay_TEST9",
                amount_minor=120050,
                currency="INR",
                status="processed",
                raw={"id": provider_id},
            )
            with self._capture_enqueue():
                from orders.held_auto_refund import reconcile_held_capture_refunds

                self.assertEqual(reconcile_held_capture_refunds(), 1)
            self.assertEqual(self.enqueued[-1], (order.pk, "pay_TEST9"))
            self._drain(order.pk)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, provider_id)
        self.assertEqual(len(CountingAdapter.create_calls()), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_settle_timeout_after_the_gateway_retries_without_a_second_refund(self):
        from django.db import OperationalError

        from orders import refunds

        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            refund = Refund.objects.get(order=order)
            real_settle = refunds.settle_refund
            settles = []

            def timeout_once(*args, **kwargs):
                settles.append(1)
                if len(settles) == 1:
                    raise OperationalError(
                        "canceling statement due to statement timeout"
                    )
                return real_settle(*args, **kwargs)

            with patch.object(refund_settlement, "settle_refund", timeout_once):
                result = held_tasks.issue_held_capture_refund.apply(
                    args=(order.pk, "pay_TEST9")
                )

        self.assertEqual(result.state, "SUCCESS")
        self.assertEqual(len(settles), 2)
        # The retry settled the marker without asking the provider again.
        self.assertEqual(len(CountingAdapter.create_calls()), 1)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_a_settle_that_cannot_commit_is_failure_with_a_recovery_marker(self):
        from django.db import OperationalError

        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            refund = Refund.objects.get(order=order)
            with patch.object(
                refund_settlement,
                "settle_refund",
                side_effect=OperationalError(
                    "canceling statement due to statement timeout"
                ),
            ) as settle:
                result = held_tasks.issue_held_capture_refund.apply(
                    args=(order.pk, "pay_TEST9")
                )
            self.assertEqual(result.state, "FAILURE")
            self.assertEqual(settle.call_count, 4)  # initial run + 3 retries
            refund.refresh_from_db()
            self.assertEqual(refund.status, Refund.Status.PENDING)
            # Durable marker: the provider id is kept and the claim released,
            # so recovery settles without calling the provider again.
            self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
            self.assertIsNone(refund.claim_token)
            self.assertEqual(len(CountingAdapter.create_calls()), 1)
            # Once the database fault clears, the marker settles the row.
            result = held_tasks.issue_held_capture_refund.apply(
                args=(order.pk, "pay_TEST9")
            )
            self.assertEqual(result.state, "SUCCESS")
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(len(CountingAdapter.create_calls()), 1)

    def test_a_retry_after_the_marker_never_resizes_the_issued_amount(self):
        # The marker pins what the gateway issued. A refund booked between the
        # settle timeout and the retry must not shrink the amount the provider paid.
        from django.db import OperationalError

        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            refund = Refund.objects.get(order=order)

            def timeout_once(*args, **kwargs):
                raise OperationalError("canceling statement due to statement timeout")

            with patch.object(refund_settlement, "settle_refund", timeout_once):
                with self.assertRaises(OperationalError):
                    execute_reserved_refund(
                        SimpleNamespace(user=None), refund_id=refund.pk
                    )
            refund.refresh_from_db()
            self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
            # A delayed webhook books an unrelated refund before the retry:
            # the provider already paid rfnd_COUNT1 for the full amount.
            Refund.objects.create(
                order=order,
                amount=Decimal("200.00"),
                reason="dashboard refund recorded late",
                kind=Refund.Kind.PARTIAL,
                status=Refund.Status.PROCESSED,
            )
            execute_reserved_refund(SimpleNamespace(user=None), refund_id=refund.pk)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        # The ledger records what the provider paid, never a resized amount.
        self.assertEqual(refund.amount, Decimal("1200.50"))
        self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
        self.assertEqual(len(CountingAdapter.create_calls()), 1)

    def test_auto_refunded_held_cannot_be_confirmed_but_can_be_cancelled(self):
        order, _client_mock = self._stock_held_via_verify(flag=True)
        self._drain(order.pk)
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
        res = client.post(f"/api/v1/admin/orders/{order.id}/fulfill/", {})
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(
            res.data["details"]["preconditions"],
            ["payment is held for refund and cannot be fulfilled"],
        )
        order.refresh_from_db()
        self.assertEqual(order.status, "pending")

    def test_sold_order_with_stale_held_stamp_still_confirms(self):
        from datetime import timedelta

        from django.utils import timezone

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
            held_for_refund_at=timezone.now(),
        )
        StockReservation.objects.create(
            product=product,
            order=order,
            owner=order.user,
            quantity=1,
            status=StockReservation.Status.CONVERTED,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.assertEqual(precondition_failures(order, "confirmed"), [])

    def test_ambiguous_cycles_bounded_by_original_expiry_then_verify_settles(self):
        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            refund = Refund.objects.get(order=order)
            original_expiry = refund.reserved_until
            self.assertGreater(original_expiry, timezone.now())
            CountingAdapter.mode = "ambiguous_always"
            for _ in range(3):
                with self.assertLogs("orders.held_auto_refund", level="CRITICAL"):
                    self._drain(order.pk)
                refund.refresh_from_db()
                self.assertEqual(refund.status, Refund.Status.PENDING)
                # Claim must NOT renew the reservation.
                self.assertEqual(refund.reserved_until, original_expiry)
                with self._capture_enqueue():
                    self.assertEqual(reconcile_held_capture_refunds(), 0)
            self.assertEqual(len(CountingAdapter.create_calls()), 3)
            self.assertEqual(len(CountingAdapter.created), 1)
            # Lapse -> sweep -> FAILED(expired) -> reconcile -> provider verify.
            Refund.objects.filter(pk=refund.pk).update(
                reserved_until=timezone.now() - timedelta(minutes=1),
                # A resend of an unanswered attempt is due.
                gateway_attempted_at=timezone.now() - timedelta(minutes=30),
            )
            call_command("sweep_refund_reservations", verbosity=0)
            refund.refresh_from_db()
            self.assertEqual(refund.status, Refund.Status.FAILED)
            self.assertEqual(refund.failure_code, Refund.FailureCode.RECONCILE_REQUIRED)
            CountingAdapter.mode = "ok"  # fetch NotFound allows verified reopen
            with self._capture_enqueue():
                self.assertEqual(reconcile_held_capture_refunds(), 1)
            self._drain(order.pk)
            with self._capture_enqueue():
                self.assertEqual(reconcile_held_capture_refunds(), 0)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(len(CountingAdapter.created), 1)
        self.assertEqual(len(CountingAdapter.create_calls()), 4)  # 3 amb + reopen
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_late_task_after_lapse_and_staff_spend_never_sends_stale_amount(self):
        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            refund = Refund.objects.get(order=order)
            self.assertEqual(refund.amount, Decimal("1200.50"))
            Refund.objects.filter(pk=refund.pk).update(
                reserved_until=timezone.now() - timedelta(minutes=1)
            )
            staff = issue_refund(
                SimpleNamespace(user=None),
                order_id=order.pk,
                amount=Decimal("200.00"),
                reason="staff partial",
                idempotency_key="staff-late-spend-d2",
                source="API",
            )
            self.assertEqual(staff.refund.status, Refund.Status.PROCESSED)
            # Late held task: lapsed reservation is refused, zero stale sends.
            self._drain(order.pk)
            refund.refresh_from_db()
            self.assertEqual(refund.status, Refund.Status.PENDING)
            self.assertEqual(
                [c for c in CountingAdapter.create_calls() if c[2] == 120050], []
            )
            self.assertEqual(Refund.refunded_total(order), Decimal("200.00"))
            # Sweep -> verify path refuses the stale amount (no balance for it).
            call_command("sweep_refund_reservations", verbosity=0)
            refund.refresh_from_db()
            self.assertEqual(
                refund.failure_code, Refund.FailureCode.RESERVATION_EXPIRED
            )
            with self.assertLogs("orders.held_auto_refund", level="CRITICAL"):
                self._drain(order.pk)
            refund.refresh_from_db()
            self.assertEqual(refund.status, Refund.Status.FAILED)
            self.assertEqual(
                [c for c in CountingAdapter.create_calls() if c[2] == 120050], []
            )
            self.assertEqual(Refund.refunded_total(order), Decimal("200.00"))

    def test_live_claim_resizes_to_remaining_after_out_of_band_spend(self):
        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            Refund.objects.create(
                order=order,
                amount=Decimal("200.00"),
                reason="gateway echo",
                kind=Refund.Kind.PARTIAL,
                status=Refund.Status.PROCESSED,
                gateway_refund_id="rfnd_OOB2",
            )
            order.payment_status = "partially_refunded"
            order.save(update_fields=["payment_status"])
            self._drain(order.pk)
        refund = Refund.objects.get(order=order, idempotency_key__startswith="held-")
        self.assertEqual(refund.amount, Decimal("1000.50"))
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        provider_key = f"refund-{refund.pk}-order-{order.pk}"
        self.assertEqual(
            CountingAdapter.create_calls(),
            [("create_refund", "pay_TEST9", 100050, provider_key)],
        )
        self.assertEqual(Refund.refunded_total(order), Decimal("1200.50"))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_reconcile_exact_key_match_ignores_staff_prefix_keys(self):
        order, _client_mock = self._stock_held_via_verify(flag=False)
        reserve_refund(
            SimpleNamespace(user=None),
            order_id=order.pk,
            amount=Decimal("200.00"),
            reason="staff handwritten key",
            idempotency_key="held-capture-review",
        )
        reserve_refund(
            SimpleNamespace(user=None),
            order_id=order.pk,
            amount=Decimal("100.00"),
            reason="staff wrong-order key",
            idempotency_key="held-capture-999999-pay_TEST9",
        )
        with self._capture_enqueue():
            self.assertEqual(reconcile_held_capture_refunds(), 0)
        self.assertEqual(self.enqueued, [])
        # Empty-gateway worker call is a loud no-op, never a fresh refund.
        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            with self.assertLogs("orders.held_auto_refund", level="CRITICAL"):
                held_tasks.issue_held_capture_refund(order.pk, "")
        self.assertEqual(Refund.objects.filter(order=order).count(), 2)
        self.assertEqual(CountingAdapter.calls, [])

    # A lost held emit heals from the stamp.

    def _held_without_intent(self, gateway="pay_LOSTINTENT"):
        order = self.make_pending_order()
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            locked.payment_status = "captured"
            locked.razorpay_payment_id = gateway
            locked.held_for_refund_at = timezone.now()
            locked.save(
                update_fields=[
                    "payment_status",
                    "razorpay_payment_id",
                    "held_for_refund_at",
                ]
            )
        return order

    def test_reconcile_recreates_lost_held_intent_from_held_stamp(self):
        # The after-commit emit can be dropped when an earlier callback
        # deadlocks; a redelivery cannot re-emit an already-captured payment,
        # so the sweep must reserve the deterministic intent from the stamp.
        order = self._held_without_intent()
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self._capture_enqueue():
                self.assertEqual(reconcile_held_capture_refunds(), 1)
            self.assertEqual(self.enqueued, [(order.pk, "pay_LOSTINTENT")])
            intent = Refund.objects.get(
                order=order,
                idempotency_key=f"held-capture-{order.pk}-pay_LOSTINTENT",
            )
            self.assertEqual(intent.status, Refund.Status.PENDING)
            # Idempotent: the intent now exists, so the next tick is quiet.
            with self._capture_enqueue():
                self.assertEqual(reconcile_held_capture_refunds(), 0)
            self.assertEqual(self.enqueued, [(order.pk, "pay_LOSTINTENT")])

    def test_reconcile_heal_books_a_committed_refund_before_reserving(self):
        # The healed intent derives from committed state too: a bare recorded
        # refund is booked before the reserve.
        order = self._held_without_intent("pay_HEALBOOK")
        self._recorded_refund("pay_HEALBOOK", "rfnd_HEALBOOK", 20000)
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self._capture_enqueue():
                self.assertEqual(reconcile_held_capture_refunds(), 1)
        intent = Refund.objects.get(
            order=order, idempotency_key=f"held-capture-{order.pk}-pay_HEALBOOK"
        )
        self.assertEqual(intent.amount, Decimal("1000.50"))
        self.assertEqual(
            Refund.objects.get(gateway_refund_id="rfnd_HEALBOOK").status,
            Refund.Status.PROCESSED,
        )

    def test_reconcile_does_not_recreate_intent_when_flag_is_off(self):
        order = self._held_without_intent("pay_LOSTOFF")
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=False):
            with self._capture_enqueue():
                self.assertEqual(reconcile_held_capture_refunds(), 0)
        self.assertEqual(self.enqueued, [])
        self.assertFalse(Refund.objects.filter(order=order).exists())

    def test_reconcile_does_not_recreate_intent_when_balance_is_settled(self):
        order = self._held_without_intent("pay_SETTLED")
        Refund.objects.create(
            order=order,
            amount=Decimal("1200.50"),
            reason="operator settled it",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_SETTLED",
        )
        with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
            with self._capture_enqueue():
                self.assertEqual(reconcile_held_capture_refunds(), 0)
        self.assertEqual(self.enqueued, [])

    def test_flag_off_after_reserve_queued_intent_drains_by_design(self):
        # Flag gates new intents (hook) only; an already-reserved intent drains
        # so held money is never stranded.
        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            self.assertEqual(self.enqueued, [(order.pk, "pay_TEST9")])
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=False,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            self._drain(order.pk)
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(len(CountingAdapter.create_calls()), 1)

    # Claim lease, settle overdraw, self-heal, crashed holder.

    def test_midflight_lapse_settle_overdrawn_never_exceeds_total(self):
        from common.models import AuditEvent

        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            refund = Refund.objects.get(order=order)
            Refund.objects.filter(pk=refund.pk).update(
                reserved_until=timezone.now() + timedelta(seconds=30)
            )
            seen = {}

            def hook(_payment_id, amount_minor, _key):
                if amount_minor != 120050 or seen:
                    return
                seen["at"] = timezone.now()
                seen["lease"] = Refund.objects.get(pk=refund.pk).reserved_until
                seen["fired"] = True
                # Mid-flight lapse, then a competing staff reservation that
                # was committed before this attempt (a pre-existing row, so
                # it exercises the settle recheck rather than the new
                # admission gate, which a fresh reserve would hit).
                Refund.objects.filter(pk=refund.pk).update(
                    reserved_until=timezone.now() - timedelta(seconds=1)
                )
                seen["staff"] = Refund.objects.create(
                    order=order,
                    amount=Decimal("200.00"),
                    reason="staff mid-flight",
                    kind=Refund.Kind.PARTIAL,
                    status=Refund.Status.PENDING,
                    reserved_until=timezone.now() + timedelta(minutes=5),
                    idempotency_key="staff-d3-overspend",
                ).pk

            CountingAdapter.on_create = hook
            with self.assertLogs("orders.refunds", level="CRITICAL") as logs:
                self._drain(order.pk)
        self.assertTrue(seen.get("fired"))
        # Claim lease extended the 30s expiry to cover the gateway call.
        self.assertGreaterEqual(seen["lease"], seen["at"] + timedelta(seconds=60))
        self.assertTrue(any("FAILED settle_overdrawn" in line for line in logs.output))
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.FAILED)
        self.assertEqual(refund.failure_code, Refund.FailureCode.SETTLE_OVERDRAWN)
        self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
        self.assertIsNone(refund.reserved_until)
        self.assertIsNone(refund.claim_token)
        staff = Refund.objects.get(pk=seen["staff"])
        self.assertEqual(staff.status, Refund.Status.PENDING)
        self.assertEqual(Refund.refunded_total(order), Decimal("0.00"))
        self.assertLessEqual(Refund.refunded_total(order), Decimal("1200.50"))
        held_creates = [c for c in CountingAdapter.create_calls() if c[2] == 120050]
        self.assertEqual(len(held_creates), 1)
        self.assertEqual(len(CountingAdapter.create_calls()), 1)
        audit = AuditEvent.objects.get(
            event_type="payment.settle_overdrawn", order=order
        )
        self.assertEqual(audit.detail["refund_id"], refund.pk)
        self.assertEqual(audit.detail["failure_code"], "settle_overdrawn")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")

    def test_settle_overdrawn_self_heals_when_blocking_reservation_swept(self):
        order, _client_mock = self._stock_held_via_verify(flag=False)
        settled_seen = []
        lifecycle.register_lifecycle_hook("refund.settled", settled_seen.append)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            refund = Refund.objects.get(order=order)
            seen = {}

            def hook(_payment_id, amount_minor, _key):
                if amount_minor != 120050 or seen:
                    return
                seen["fired"] = True
                Refund.objects.filter(pk=refund.pk).update(
                    reserved_until=timezone.now() - timedelta(seconds=1)
                )
                # A reservation committed before this attempt (direct row, so
                # the new admission gate is not what this test measures).
                Refund.objects.create(
                    order=order,
                    amount=Decimal("200.00"),
                    reason="staff block",
                    kind=Refund.Kind.PARTIAL,
                    status=Refund.Status.PENDING,
                    reserved_until=timezone.now() + timedelta(minutes=5),
                    idempotency_key="staff-d3-block",
                )

            CountingAdapter.on_create = hook
            with self.assertLogs("orders.refunds", level="CRITICAL"):
                self._drain(order.pk)
            refund.refresh_from_db()
            self.assertEqual(refund.failure_code, Refund.FailureCode.SETTLE_OVERDRAWN)
            self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
            self.assertEqual(len(CountingAdapter.create_calls()), 1)
            self.assertEqual(Refund.refunded_total(order), Decimal("0.00"))
            # Still blocked: repeat is quiet INFO, no second create, same row.
            with self.assertLogs("orders.refunds", level="INFO") as logs:
                self._drain(order.pk)
            self.assertTrue(
                any("settle_overdrawn still exceeds" in line for line in logs.output)
            )
            self.assertFalse(any(line.startswith("CRITICAL") for line in logs.output))
            refund.refresh_from_db()
            self.assertEqual(refund.status, Refund.Status.FAILED)
            self.assertEqual(len(CountingAdapter.create_calls()), 1)
            # Balance frees: blocking reservation lapses and is swept.
            staff = Refund.objects.get(idempotency_key="staff-d3-block")
            Refund.objects.filter(pk=staff.pk).update(
                reserved_until=timezone.now() - timedelta(seconds=1)
            )
            call_command("sweep_refund_reservations", verbosity=0)
            staff.refresh_from_db()
            self.assertEqual(staff.failure_code, Refund.FailureCode.RESERVATION_EXPIRED)
            CountingAdapter.fetch_record = RefundRecord(
                id="rfnd_COUNT1",
                payment_id="pay_TEST9",
                amount_minor=120050,
                currency="INR",
                status="processed",
                raw={"id": "rfnd_COUNT1", "status": "processed"},
            )
            with self._capture_enqueue():
                self.assertEqual(reconcile_held_capture_refunds(), 1)
            self.assertEqual(self.enqueued[-1], (order.pk, "pay_TEST9"))
            with self.captureOnCommitCallbacks(execute=True):
                self._drain(order.pk)
            self._drain(order.pk)  # replay: no second create, no second emit
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(refund.gateway_refund_id, "rfnd_COUNT1")
        self.assertEqual(len(CountingAdapter.create_calls()), 1)
        self.assertEqual(len(CountingAdapter.created), 1)
        self.assertEqual(Refund.refunded_total(order), Decimal("1200.50"))
        self.assertEqual(len(settled_seen), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")

    def test_provider_refused_after_notfound_reopen_heals_via_reconcile(self):
        # A NotFound reopen refused at create rewrites to provider_refused; the
        # held reconcile must still re-enqueue it.
        order, _client_mock = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(order.pk))
            refund = Refund.objects.get(order=order)
            Refund.objects.filter(pk=refund.pk).update(
                reserved_until=timezone.now() - timedelta(seconds=1)
            )
            call_command("sweep_refund_reservations", verbosity=0)
            refund.refresh_from_db()
            self.assertEqual(
                refund.failure_code, Refund.FailureCode.RESERVATION_EXPIRED
            )
            CountingAdapter.mode = "refuse"
            self._drain(order.pk)  # fetch NotFound -> reopen -> create refused
            refund.refresh_from_db()
            self.assertEqual(refund.status, Refund.Status.FAILED)
            self.assertEqual(refund.failure_code, Refund.FailureCode.PROVIDER_REFUSED)
            CountingAdapter.mode = "ok"
            with self._capture_enqueue():
                self.assertEqual(reconcile_held_capture_refunds(), 1)
            self.assertEqual(self.enqueued[-1], (order.pk, "pay_TEST9"))
            self._drain(order.pk)
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertIsNone(refund.failure_code)
        self.assertEqual(Refund.refunded_total(order), Decimal("1200.50"))
        self.assertEqual(len(CountingAdapter.created), 1)

    def test_reconcile_drives_lapsed_claimless_and_leaves_live_claim(self):
        crashed_order, _m1 = self._stock_held_via_verify(flag=False)
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with self._capture_enqueue():
                auto_refund_held_capture(_event(crashed_order.pk))
            crashed = Refund.objects.get(
                order=crashed_order, idempotency_key__startswith="held-"
            )
            past = timezone.now() - timedelta(seconds=1)
            Refund.objects.filter(pk=crashed.pk).update(reserved_until=past)
            # Live-claim held row on the same order (different gateway key).
            live = reserve_refund(
                SimpleNamespace(user=None),
                order_id=crashed_order.pk,
                amount=Decimal("100.00"),
                reason="live worker row",
                idempotency_key=f"held-capture-{crashed_order.pk}-pay_LIVE9",
            ).refund
            Refund.objects.filter(pk=live.pk).update(
                reserved_until=past, claim_token="live-worker-d3"
            )
            self.enqueued.clear()
            with self._capture_enqueue():
                self.assertEqual(reconcile_held_capture_refunds(), 1)
            self.assertEqual(self.enqueued, [(crashed_order.pk, "pay_TEST9")])
            crashed.refresh_from_db()
            self.assertEqual(crashed.status, Refund.Status.FAILED)
            self.assertEqual(
                crashed.failure_code, Refund.FailureCode.RESERVATION_EXPIRED
            )
            live.refresh_from_db()
            self.assertEqual(live.status, Refund.Status.PENDING)
            self.assertEqual(live.claim_token, "live-worker-d3")
            self.assertIsNotNone(live.reserved_until)
            self.assertLessEqual(live.reserved_until, timezone.now())
            # One reconcile tick heals the crashed holder end to end.
            self._drain(crashed_order.pk)
            live.refresh_from_db()
            self.assertEqual(live.status, Refund.Status.PENDING)
            self.assertEqual(live.claim_token, "live-worker-d3")
        crashed.refresh_from_db()
        self.assertEqual(crashed.status, Refund.Status.PROCESSED)
        live_key = f"refund-{live.pk}-order-{crashed_order.pk}"
        self.assertEqual(
            [c for c in CountingAdapter.create_calls() if c[3] == live_key], []
        )
        self.assertEqual(len(CountingAdapter.create_calls()), 1)

    def test_webhook_held_path_reserves_and_enqueues_then_worker_settles(self):
        order = self.make_pending_order()
        product = self.add_item(order, quantity=4)
        Product.objects.filter(pk=product.pk).update(stock=1)
        product.variants.update(stock=1)
        client_mock = self.razorpay_mock(order_id=order.razorpay_order_id)
        client_mock.refund.create.return_value = {
            "id": "rfnd_AUTOWH",
            "status": "processed",
        }
        with self._capture_enqueue():
            with override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True):
                with self.captureOnCommitCallbacks(execute=True):
                    res = self.deliver(
                        self.capture_event(order), event_id="evt_AUTOWH1"
                    )
        self.assertEqual(res.status_code, 200, res.data)
        client_mock.refund.create.assert_not_called()
        self.assertEqual(self.enqueued, [(order.pk, "pay_TEST9")])
        self.assertEqual(Refund.objects.get(order=order).status, Refund.Status.PENDING)
        self._drain(order.pk)
        client_mock.refund.create.assert_called_once()
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(order.status, "pending")

    def _recorded_refund(self, gateway, refund_id, amount_minor):
        body = {
            "event": "payment.refunded",
            "payload": {
                "refund": {
                    "entity": {
                        "id": refund_id,
                        "payment_id": gateway,
                        "amount": amount_minor,
                        "currency": "INR",
                        "status": "processed",
                    }
                }
            },
        }
        return PaymentEvent.objects.create(
            event_id=f"evt_{refund_id}",
            event_type="payment.refunded",
            gateway_payment_id=gateway,
            amount=Decimal(amount_minor) / 100,
            payload=body,
            outcome=PaymentEvent.Outcome.RECORDED,
        )

    def test_a_later_refund_clamps_then_supersedes_the_held_intent(self):
        # A partial refund booked after the intent is reserved resizes the promise
        # under the order lock; the last refund voids it rather than leave it oversized.
        order, _client_mock = self._stock_held_via_verify(flag=True)
        intent = Refund.objects.get(order=order)
        self.assertEqual(intent.amount, Decimal("1200.50"))

        self._recorded_refund("pay_TEST9", "rfnd_CLAMP1", 20000)
        _reconcile_bound_refunds("pay_TEST9")
        intent.refresh_from_db()
        self.assertEqual(intent.amount, Decimal("1000.50"))
        self.assertEqual(intent.status, Refund.Status.PENDING)
        self.assertLessEqual(
            Refund.refunded_total(order) + Refund.reserved_total(order),
            order.total_amount,
        )

        self._recorded_refund("pay_TEST9", "rfnd_CLAMP2", 100050)
        _reconcile_bound_refunds("pay_TEST9")
        intent.refresh_from_db()
        self.assertEqual(intent.status, Refund.Status.FAILED)
        self.assertEqual(intent.failure_code, "superseded")
        self.assertIsNone(intent.reserved_until)

        # Idempotent: a repeated reconcile changes nothing, and neither the
        # sweep nor the heal re-issues a superseded intent.
        self.enqueued.clear()
        _reconcile_bound_refunds("pay_TEST9")
        with self._capture_enqueue():
            self.assertEqual(reconcile_held_capture_refunds(), 0)
        self.assertEqual(self.enqueued, [])
        intent.refresh_from_db()
        self.assertEqual(intent.failure_code, "superseded")
        self.assertEqual(Refund.objects.filter(order=order).count(), 3)


@tag("orders")
class ClampPairingTests(WebhookTestCase):
    """An echo and its reservation are one money."""

    def _captured_order(self):
        order = self.make_pending_order()
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            locked.payment_status = "captured"
            locked.razorpay_payment_id = "pay_TEST9"
            locked.paid_at = timezone.now()
            locked.save(
                update_fields=["payment_status", "razorpay_payment_id", "paid_at"]
            )
        order.refresh_from_db()
        return order

    def test_echo_and_its_pending_reservation_are_deducted_once(self):
        order = self._captured_order()
        now = timezone.now()
        live = now + timedelta(hours=1)
        Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="staff partial",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=live,
            idempotency_key="staff-echo-1",
        )
        held = Refund.objects.create(
            order=order,
            amount=Decimal("900.50"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PENDING,
            reserved_until=live,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
        )
        echo = Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="provider echo of the staff refund",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_ECHO1",
        )

        reconcile_held_intent(order)
        held.refresh_from_db()
        self.assertEqual(held.amount, Decimal("900.50"))

        # The pairing leaves no state behind: deleting the echo cannot change
        # the (never shrunk) intent.
        echo.delete()
        reconcile_held_intent(order)
        held.refresh_from_db()
        self.assertEqual(held.amount, Decimal("900.50"))

        # And the worker asks for the true remaining, not the double-deducted one.
        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            execute_reserved_refund(SimpleNamespace(user=None), refund_id=held.pk)
        self.assertEqual(CountingAdapter.create_calls()[0][2], 90050)

    def test_reservation_with_a_gateway_id_is_never_amount_paired(self):
        # A reservation that knows its provider refund id is released only by THAT
        # echo; crediting another same-amount echo drops it and leaves nothing to retry.
        from orders.refunds import unrepresented_reserved_total

        order = self._captured_order()
        Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="staff attempt with a known provider id",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=timezone.now() + timedelta(hours=1),
            gateway_refund_id="rfnd_KNOWN",
        )
        Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="independent provider refund",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_OTHER",
        )

        self.assertEqual(unrepresented_reserved_total(order), Decimal("300.00"))

    def _ambiguous_echo_scene(self):
        order = self._captured_order()
        now = timezone.now()
        live = now + timedelta(hours=1)
        staff = Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="staff partial",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=live,
            idempotency_key="staff-ambiguous-echo",
            # The staff call is in flight; the echo below may be its lost
            # response or an independent refund.
            gateway_attempted_at=now,
        )
        held = Refund.objects.create(
            order=order,
            amount=Decimal("900.50"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PENDING,
            reserved_until=live,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
        )
        Refund.objects.create(
            order=order,
            amount=Decimal("300.00"),
            reason="independent provider refund",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_INDEPENDENT",
        )
        return order, staff, held

    def test_worker_defers_while_an_echo_cannot_be_attributed(self):
        # Crediting an unattributable echo to the live staff reservation over-sizes
        # the held call (900.50 not 600.50); admission defers until staff settles.
        order, _staff, held = self._ambiguous_echo_scene()

        CountingAdapter.reset()
        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            execute_reserved_refund(SimpleNamespace(user=None), refund_id=held.pk)

        held.refresh_from_db()
        self.assertEqual(held.status, Refund.Status.PENDING)
        self.assertIsNone(held.claim_token)
        self.assertEqual(CountingAdapter.create_calls(), [])

    def test_worker_sends_the_true_balance_once_the_competing_reservation_settles(self):
        # Liveness for the deferral above: once the staff attempt settles, the echo
        # is unambiguous and the held call is sized from money actually returned.
        order, staff, held = self._ambiguous_echo_scene()
        Refund.objects.filter(pk=staff.pk).update(
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_STAFF",
            reserved_until=None,
        )

        CountingAdapter.reset()
        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            execute_reserved_refund(SimpleNamespace(user=None), refund_id=held.pk)

        held.refresh_from_db()
        self.assertEqual(held.status, Refund.Status.PROCESSED)
        self.assertEqual(CountingAdapter.create_calls()[0][2], 60050)

    def _lapsed_held_and_staff_with_echo(self):
        order = self._captured_order()
        now = timezone.now()
        live = now + timedelta(hours=1)
        held = Refund.objects.create(
            order=order,
            amount=Decimal("600.25"),
            reason="Held capture auto-refund",
            kind=Refund.Kind.FULL,
            status=Refund.Status.PENDING,
            reserved_until=live,
            idempotency_key=f"held-capture-{order.pk}-pay_TEST9",
        )
        staff = Refund.objects.create(
            order=order,
            amount=Decimal("600.25"),
            reason="staff partial, response lost",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=live,
            idempotency_key="staff-lost-response",
            gateway_attempted_at=now,
        )
        echo = Refund.objects.create(
            order=order,
            amount=Decimal("600.25"),
            reason="provider echo of the staff refund",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_STAFF",
        )
        return order, held, staff, echo

    def _expire_and_drain(self, order, held, staff, fetch_record):
        # Both reservations lapse; the staff response never arrived, so its
        # row is unresolved with attempt evidence.
        from orders import held_auto_refund as held_module

        Refund.objects.filter(pk__in=[held.pk, staff.pk]).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        CountingAdapter.reset()
        CountingAdapter.fetch_record = fetch_record
        with override_settings(
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
        ):
            with patch.object(held_module, "_enqueue"):
                reconcile_held_capture_refunds()
            execute_held_capture_refund(order.pk, "pay_TEST9")

    def test_expired_held_intent_does_not_adopt_a_staff_echo(self):
        # Admission defers on the unattributable echo; after the held intent lapses
        # and is swept, verify-then-reopen leaves it FAILED without adopting the echo.
        order, held, staff, echo = self._lapsed_held_and_staff_with_echo()

        CountingAdapter.reset()
        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            execute_reserved_refund(SimpleNamespace(user=None), refund_id=held.pk)
        held.refresh_from_db()
        self.assertEqual(held.status, Refund.Status.PENDING)  # deferred
        self.assertEqual(CountingAdapter.create_calls(), [])

        self._expire_and_drain(
            order,
            held,
            staff,
            RefundRecord(
                id="rfnd_STAFF",
                payment_id="pay_TEST9",
                amount_minor=60025,
                currency="INR",
                status="processed",
                raw={},
            ),
        )

        held.refresh_from_db()
        self.assertEqual(held.status, Refund.Status.FAILED)
        self.assertIsNone(held.gateway_refund_id)
        self.assertTrue(Refund.objects.filter(pk=echo.pk).exists())
        self.assertEqual(CountingAdapter.create_calls(), [])

    def test_expired_held_intent_adopts_its_own_echo_by_attempt_note(self):
        # Control: the ownership rule still adopts an echo the provider record
        # proves is this attempt's (its row-derived note), with no second call.
        order, held, staff, echo = self._lapsed_held_and_staff_with_echo()
        self._expire_and_drain(
            order,
            held,
            staff,
            RefundRecord(
                id="rfnd_OWN",
                payment_id="pay_TEST9",
                amount_minor=60025,
                currency="INR",
                status="processed",
                raw={
                    "notes": {
                        "refund_attempt": f"refund-{held.pk}-order-{order.pk}",
                    }
                },
            ),
        )

        held.refresh_from_db()
        self.assertEqual(held.status, Refund.Status.PROCESSED)
        self.assertEqual(held.gateway_refund_id, "rfnd_OWN")
        self.assertEqual(CountingAdapter.create_calls(), [])
        self.assertFalse(Refund.objects.filter(pk=echo.pk).exists())

    def test_expired_held_intent_does_not_adopt_a_swept_staff_echo(self):
        # Once the sweep marks the staff attempt FAILED reconcile_required, it still
        # counts as a possible echo owner; a FAILED attempt may have moved money.
        from io import StringIO

        from django.core.management import call_command

        order, held, staff, echo = self._lapsed_held_and_staff_with_echo()
        Refund.objects.filter(pk__in=[held.pk, staff.pk]).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            call_command("sweep_refund_reservations", stdout=StringIO())
        staff.refresh_from_db()
        self.assertEqual(staff.status, Refund.Status.FAILED)
        self.assertEqual(staff.failure_code, Refund.FailureCode.RECONCILE_REQUIRED)

        CountingAdapter.reset()
        CountingAdapter.fetch_record = RefundRecord(
            id="rfnd_STAFF",
            payment_id="pay_TEST9",
            amount_minor=60025,
            currency="INR",
            status="processed",
            raw={},
        )
        with override_settings(
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
        ):
            execute_held_capture_refund(order.pk, "pay_TEST9")

        held.refresh_from_db()
        self.assertEqual(held.status, Refund.Status.FAILED)
        self.assertIsNone(held.gateway_refund_id)
        self.assertTrue(Refund.objects.filter(pk=echo.pk).exists())
        self.assertEqual(CountingAdapter.create_calls(), [])

    def test_echo_vanishing_between_candidate_and_guard_is_not_adopted(self):
        # A concurrent coalescer can delete the echo after _echo_candidate read it
        # and before the locked ownership recheck, so a vanished echo is not adopted.
        from orders import held_auto_refund as held_module

        order, held, staff, echo = self._lapsed_held_and_staff_with_echo()
        Refund.objects.filter(pk__in=[held.pk, staff.pk]).update(
            reserved_until=timezone.now() - timedelta(seconds=1)
        )
        CountingAdapter.reset()

        def fetch_and_consume(_adapter, payment_id, refund_id):
            # The racing coalescer's delete lands between the candidate read
            # and the guard.
            Refund.objects.filter(pk=echo.pk).delete()
            return RefundRecord(
                id="rfnd_STAFF",
                payment_id="pay_TEST9",
                amount_minor=60025,
                currency="INR",
                status="processed",
                raw={},
            )

        with patch.object(CountingAdapter, "fetch_refund", fetch_and_consume):
            with override_settings(
                PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
                PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            ):
                with patch.object(held_module, "_enqueue"):
                    reconcile_held_capture_refunds()
                execute_held_capture_refund(order.pk, "pay_TEST9")

        held.refresh_from_db()
        self.assertEqual(held.status, Refund.Status.FAILED)
        self.assertIsNone(held.gateway_refund_id)
        self.assertFalse(Refund.objects.filter(pk=echo.pk).exists())


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class HeldOverReserveRaceTests(TransactionTestCase):
    """A partial refund committing between the bind's balance read and the held
    reservation must not oversize the intent; two connections, so PostgreSQL only."""

    reset_sequences = True

    def _deliver(self, body, event_id):
        raw = json.dumps(body).encode("utf-8")
        signature = hmac.new(
            WEBHOOK_SECRET.encode("utf-8"), raw, hashlib.sha256
        ).hexdigest()
        return self.client.post(
            WEBHOOK_URL,
            data=raw,
            content_type="application/json",
            HTTP_X_RAZORPAY_EVENT_ID=event_id,
            HTTP_X_RAZORPAY_SIGNATURE=signature,
        )

    def test_refund_committing_before_the_held_reserve_keeps_intent_true(self):
        if connection.vendor != "postgresql":
            self.skipTest(
                "over-reserve race is a two-connection commit-ordering proof; "
                "only PostgreSQL makes it real"
            )
        CountingAdapter.reset()
        user = get_user_model().objects.create_user(
            "held-over-buyer", "ho@example.com", "S3cure-Passphrase!"
        )
        order = Order.objects.create(
            user=user,
            full_name="Over Buyer",
            phone="9876543210",
            address="12 Race Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            status="cancelled",
            razorpay_order_id="order_HELDOVER",
        )
        order.order_number = f"ORD-2026-{order.pk:08d}"
        order.save(update_fields=["order_number"])
        payment = "pay_HELDOVER"
        refund_body = {
            "event": "payment.refunded",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_HELDOVER",
                        "payment_id": payment,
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
                        "id": payment,
                        "order_id": "order_HELDOVER",
                        "amount": 120050,
                        "currency": "INR",
                        "captured": True,
                        "status": "captured",
                    }
                }
            },
        }

        looked_up = threading.Event()
        release = threading.Event()
        errors = {}

        def run_refund():
            # The racing delivery's committed aftermath: it looked the order
            # up while the bind was uncommitted (found none) and holds its
            # commit until the held hook is about to read the balance.
            try:
                with transaction.atomic():
                    PaymentEvent.objects.create(
                        event_id="evt_HELDOVER_REFUND",
                        event_type="payment.refunded",
                        gateway_payment_id=payment,
                        amount=Decimal("200.00"),
                        payload=refund_body,
                        outcome=PaymentEvent.Outcome.RECORDED,
                    )
                    looked_up.set()
                    if not release.wait(30):
                        raise AssertionError("held reservation never started")
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors["refund"] = exc
            finally:
                connection.close()

        thread = threading.Thread(target=run_refund)
        thread.start()
        self.assertTrue(looked_up.wait(30), "refund delivery never looked up")

        # Release the refund exactly in the window: after the bind committed
        # its scan, before the held hook reserves.
        register()  # a sibling suite may have cleared the registry
        hooks = lifecycle._HOOKS[HELD]
        index = hooks.index(auto_refund_held_capture)
        original = hooks[index]

        def release_then_run(event):
            release.set()
            thread.join(30)
            self.assertFalse(thread.is_alive(), "refund delivery hung")
            return original(event)

        hooks[index] = release_then_run
        self.addCleanup(hooks.__setitem__, index, original)

        enqueued = []

        def eager_enqueue(*args):
            enqueued.append(args)
            execute_held_capture_refund(*args)

        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with patch.object(
                held_tasks.issue_held_capture_refund,
                "delay",
                side_effect=eager_enqueue,
            ):
                response = self._deliver(capture_body, "evt_HELDOVER_CAPTURE")
        self.assertEqual(response.status_code, 200)
        thread.join(30)
        self.assertEqual(errors, {})

        intent = Refund.objects.get(
            order=order, idempotency_key=f"held-capture-{order.pk}-{payment}"
        )
        # The true remaining after the 200 partial: 1000.50, not 1200.50.
        self.assertEqual(intent.amount, Decimal("1000.50"))
        self.assertEqual(intent.status, Refund.Status.PROCESSED)
        self.assertEqual(len(CountingAdapter.create_calls()), 1)
        self.assertEqual(CountingAdapter.create_calls()[0][2], 100050)
        self.assertEqual(enqueued, [(order.pk, payment)])
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertLessEqual(
            Refund.refunded_total(order) + Refund.reserved_total(order),
            order.total_amount,
        )


@tag("orders")
@skipUnless(connection.vendor == "postgresql", "flaky on SQLite: table locks")
class ConcurrentEmitTests(TransactionTestCase):
    """Two real threads emit the same held event: one intent, one task."""

    def test_concurrent_emits_produce_one_intent_one_enqueue_zero_calls(self):
        CountingAdapter.reset()
        user = get_user_model().objects.create_user(
            "held-concurrent-buyer", "hc@example.com", "S3cure-Passphrase!"
        )
        order = Order.objects.create(
            user=user,
            full_name="Concurrent Buyer",
            phone="9876543210",
            address="12 Race Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            payment_status="captured",
            razorpay_payment_id="pay_TEST9",
            razorpay_order_id="order_TEST9CONC",
            paid_at=timezone.now(),
        )
        enqueued = []
        barrier = threading.Barrier(2)
        errors = []

        def attempt():
            from django.db import connection

            try:
                barrier.wait(timeout=5)
                auto_refund_held_capture(_event(order.pk))
            except Exception as exc:  # surfaced by the assertion below
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with patch.object(
                held_tasks.issue_held_capture_refund,
                "delay",
                side_effect=lambda *args: enqueued.append(args),
            ):
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=15)
        self.assertFalse(any(t.is_alive() for t in threads), "emit thread hung")
        self.assertEqual(errors, [])
        self.assertEqual(Refund.objects.filter(order=order).count(), 1)
        self.assertEqual(enqueued, [(order.pk, "pay_TEST9")])
        self.assertEqual(CountingAdapter.calls, [])
        # The single enqueued task settles exactly once.
        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            held_tasks.issue_held_capture_refund(order.pk, "pay_TEST9")
        self.assertEqual(len(CountingAdapter.create_calls()), 1)
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")


@tag("orders")
class ClaimExclusivityTests(TransactionTestCase):
    """A stalls in the gateway, B tries, A resumes: exactly one create call
    and one refund.settled emit."""

    def test_stalled_executor_blocks_second_claim_one_create_one_settle(self):
        CountingAdapter.reset()
        user = get_user_model().objects.create_user(
            "held-stall-buyer", "hs@example.com", "S3cure-Passphrase!"
        )
        order = Order.objects.create(
            user=user,
            full_name="Stall Buyer",
            phone="9876543210",
            address="12 Stall Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            payment_status="captured",
            razorpay_payment_id="pay_TEST9",
            razorpay_order_id="order_TEST9STALL",
            paid_at=timezone.now(),
        )
        enqueued = []
        with override_settings(
            PAYMENT_HELD_CAPTURE_AUTO_REFUND=True,
            PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER,
        ):
            with patch.object(
                held_tasks.issue_held_capture_refund,
                "delay",
                side_effect=lambda *args: enqueued.append(args),
            ):
                auto_refund_held_capture(_event(order.pk))
        self.assertEqual(enqueued, [(order.pk, "pay_TEST9")])
        settled_seen = []
        lifecycle.register_lifecycle_hook("refund.settled", settled_seen.append)
        errors = []
        CountingAdapter.mode = "stall_first"

        def run_worker():
            from django.db import connection

            try:
                held_tasks.issue_held_capture_refund(order.pk, "pay_TEST9")
            except Exception as exc:  # surfaced by assertions below
                errors.append(exc)
            finally:
                connection.close()

        with override_settings(PAYMENT_PROVIDER_ADAPTER=COUNTING_ADAPTER):
            thread_a = threading.Thread(target=run_worker)
            thread_a.start()
            self.assertTrue(
                CountingAdapter.stall_entered.wait(timeout=10),
                "executor A never reached the gateway",
            )
            # B tries while A is stalled inside the gateway call: claim must
            # fail with no second provider call.
            thread_b = threading.Thread(target=run_worker)
            thread_b.start()
            thread_b.join(timeout=10)
            self.assertFalse(thread_b.is_alive(), "executor B hung on claim")
            self.assertEqual(len(CountingAdapter.create_calls()), 1)
            CountingAdapter.stall_release.set()
            thread_a.join(timeout=10)
        self.assertFalse(thread_a.is_alive(), "executor A hung after release")
        self.assertEqual(errors, [])
        self.assertEqual(len(CountingAdapter.create_calls()), 1)
        self.assertEqual(len(CountingAdapter.created), 1)
        refund = Refund.objects.get(order=order)
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        self.assertEqual(len(settled_seen), 1)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")


@tag("orders")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class OversizedHeldRefundRaceTests(TransactionTestCase):
    """A partial refund committed during the bind is net before the held intent's
    amount is fixed, even with the worker eager; two connections, PostgreSQL only."""

    reset_sequences = True

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        # Registry isolation: other suites clear the global hook registry.
        register()

    def test_partial_refund_committed_during_bind_caps_the_held_refund(self):
        import hashlib
        import hmac
        import json

        import razorpay
        from django.db import connection

        from common.models import AuditEvent
        from orders import held_auto_refund
        from orders.models import OrderItem, PaymentEvent
        from orders.tests_webhooks import WEBHOOK_URL
        from orders.webhooks import _apply_captured, _dedup_key, _minimised_payload
        from products.models import Product

        if connection.vendor != "postgresql":
            self.skipTest(
                "overlap race is a two-connection commit-ordering proof; "
                "only PostgreSQL makes it real"
            )
        buyer = get_user_model().objects.create_user(
            "held-overlap-buyer", "ho@example.com", "S3cure-Passphrase!"
        )
        product = Product.objects.create(
            name="Held Overlap",
            description="",
            price=Decimal("600.25"),
            size=50,
            stock=1,
            category="Floral",
        )
        order = Order.objects.create(
            user=buyer,
            full_name="Held Buyer",
            phone="9876543210",
            address="12 Race Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1200.50"),
            razorpay_order_id="order_HELDRACE",
        )
        order.order_number = f"ORD-2026-{order.pk:08d}"
        order.save(update_fields=["order_number"])
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=product.price,
            quantity=2,
            subtotal=product.price * 2,
        )

        refund_body = {
            "event": "payment.refunded",
            "payload": {
                "refund": {
                    "entity": {
                        "id": "rfnd_HELDRACE",
                        "payment_id": "pay_HELDRACE",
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
                        "id": "pay_HELDRACE",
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
            try:
                with transaction.atomic():
                    event = PaymentEvent.objects.create(
                        event_id="evt_HELD_CAPTURE_INFLIGHT",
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
        raw = json.dumps(refund_body).encode("utf-8")
        with (
            override_settings(PAYMENT_HELD_CAPTURE_AUTO_REFUND=True),
            patch.object(razorpay, "Client") as client_cls,
            patch.object(
                held_auto_refund,
                "_enqueue",
                side_effect=lambda opk, gw: held_tasks.issue_held_capture_refund(
                    opk, gw
                ),
            ),
        ):
            client_cls.return_value.refund.create.return_value = {
                "id": "rfnd_HELDKEEP",
                "status": "processed",
            }
            try:
                self.assertTrue(
                    capture_in_flight.wait(30),
                    "capture never reached its commit window",
                )
                refunded = self.client.post(
                    WEBHOOK_URL,
                    data=raw,
                    content_type="application/json",
                    HTTP_X_RAZORPAY_EVENT_ID="evt_HELD_REFUND_LATE",
                    HTTP_X_RAZORPAY_SIGNATURE=hmac.new(
                        WEBHOOK_SECRET.encode("utf-8"), raw, hashlib.sha256
                    ).hexdigest(),
                )
                self.assertEqual(refunded.status_code, 200)
            finally:
                refund_committed.set()
                thread.join(30)
        self.assertFalse(thread.is_alive(), "capture thread hung")
        self.assertEqual(errors, {})

        create_calls = client_cls.return_value.refund.create.call_args_list
        self.assertEqual(len(create_calls), 1, create_calls)
        self.assertEqual(
            create_calls[0].args[0]["amount"],
            100050,
            "the held refund must be net of the partial refund committed "
            "during the bind",
        )
        early_refund = Refund.objects.get(gateway_refund_id="rfnd_HELDRACE")
        self.assertEqual(early_refund.amount, Decimal("200.00"))
        self.assertEqual(early_refund.status, Refund.Status.PROCESSED)
        refund = Refund.objects.get(idempotency_key__startswith="held-capture-")
        self.assertEqual(refund.amount, Decimal("1000.50"))
        self.assertEqual(refund.status, Refund.Status.PROCESSED)
        early = PaymentEvent.objects.get(event_id="evt_HELD_REFUND_LATE")
        self.assertEqual(early.order, order)
        self.assertEqual(early.outcome, PaymentEvent.Outcome.APPLIED)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "refunded")
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type="payment.held_refund_narrowed"
            ).count(),
            0,
        )
