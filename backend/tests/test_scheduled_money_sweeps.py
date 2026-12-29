"""Wave2-D slice (#86/#115 residuals): beat schedule for the read-only
reconcile, refund-reservation sweep and payment-event purge; the drain
backlog-age alert; and deadlock-retry exhaustion visibility.

Every cadence/retention literal below is hand-written, never recomputed
from the setting under test, so a mutant changing a default or a schedule
entry cannot recompute its way to green.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import caches
from django.db import OperationalError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone as dj_timezone

from common.sentry import build_before_send
from common.testing import ApiTestCase
from config import celery_app
from ops import alerts
from ops import tasks as ops_tasks
from orders import tasks as orders_tasks
from orders.inventory import with_deadlock_retries
from orders.models import Order, PaymentEvent, Refund

NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)

# Hand-written expected schedule (whole-dict pins, set-diff against base).
EXPECTED_BASE_KEYS = {
    "expire_reservations",
    "drain_notification_outbox",
    "purge_notification_outbox",
    "issue_gst_documents",
}
EXPECTED_EXTRA_KEYS = {
    "drain_recorded_captures",
    # Devin #299 thread 2: the recorded refund event is the durable retry.
    "drain_recorded_refunds",
    "reconcile_payments",
    "reconcile_held_capture_refunds",  # task: PR193-delta2 (was delta1 omission)
    "sweep_refund_reservations",
    "purge_payment_events",
    # D2 (#348): the healer for captured money on a pending order.
    "heal_stranded_captures",
    "drain_sale_cleanups",
    # Load gauges behind the connection, backlog and drift alerts.
    "collect_load_metrics",
    "collect_drift_metrics",
}
EXPECTED_EXTRA_TASKS = {
    "collect_load_metrics": "ops.tasks.collect_load_metrics",
    "collect_drift_metrics": "ops.tasks.collect_drift_metrics",
    "drain_recorded_captures": "orders.tasks.drain_recorded_captures",
    "drain_recorded_refunds": "orders.tasks.drain_recorded_refunds",
    "reconcile_payments": "ops.tasks.reconcile_payments",
    "reconcile_held_capture_refunds": "orders.tasks.reconcile_held_capture_refunds",
    "sweep_refund_reservations": "orders.tasks.sweep_refund_reservations",
    "purge_payment_events": "orders.tasks.purge_payment_events",
    "heal_stranded_captures": "orders.tasks.heal_stranded_captures",
    "drain_sale_cleanups": "cart.tasks.drain_sale_cleanups",
}


class ExtraScheduleShapeTests(SimpleTestCase):
    def test_base_schedule_keys_are_unchanged(self):
        self.assertEqual(set(settings.CELERY_BEAT_SCHEDULE), EXPECTED_BASE_KEYS)
        self.assertEqual(
            settings.CELERY_BEAT_SCHEDULE["expire_reservations"]["task"],
            "common.tasks.expire_reservations",
        )
        self.assertEqual(
            settings.CELERY_BEAT_SCHEDULE["drain_notification_outbox"]["task"],
            "common.tasks.drain_notification_outbox",
        )
        self.assertEqual(
            settings.CELERY_BEAT_SCHEDULE["purge_notification_outbox"]["task"],
            "common.tasks.purge_notification_outbox",
        )

    def test_extra_schedule_is_exactly_the_money_path_entries(self):
        self.assertEqual(set(settings.CELERY_BEAT_EXTRA_SCHEDULE), EXPECTED_EXTRA_KEYS)
        self.assertEqual(
            set(settings.CELERY_BEAT_EXTRA_SCHEDULE) - EXPECTED_BASE_KEYS,
            EXPECTED_EXTRA_KEYS,
        )
        self.assertFalse(set(settings.CELERY_BEAT_EXTRA_SCHEDULE) & EXPECTED_BASE_KEYS)

    def test_extra_schedule_tasks_are_the_literal_dotted_paths(self):
        for key, dotted in EXPECTED_EXTRA_TASKS.items():
            with self.subTest(key=key):
                self.assertEqual(
                    settings.CELERY_BEAT_EXTRA_SCHEDULE[key]["task"], dotted
                )

    def test_extra_schedule_cadences_are_the_literal_defaults(self):
        # Wall-clock anchored crontabs: a beat restart installs fresh
        # entries, so an interval would restart its timer and frequent
        # releases could postpone a daily sweep indefinitely.
        extra = settings.CELERY_BEAT_EXTRA_SCHEDULE
        reconcile = extra["reconcile_payments"]["schedule"]
        self.assertEqual(reconcile.minute, {11})
        self.assertEqual(reconcile.hour, set(range(24)))
        sweep = extra["sweep_refund_reservations"]["schedule"]
        self.assertEqual(sweep.minute, {23})
        self.assertEqual(sweep.hour, {3})
        purge = extra["purge_payment_events"]["schedule"]
        self.assertEqual(purge.minute, {37})
        self.assertEqual(purge.hour, {3})
        self.assertEqual(
            extra["drain_recorded_captures"]["schedule"].run_every,
            timedelta(seconds=60),
        )
        self.assertEqual(
            extra["reconcile_held_capture_refunds"]["schedule"].run_every,
            timedelta(seconds=60),
        )
        self.assertEqual(
            extra["drain_recorded_refunds"]["schedule"].run_every,
            timedelta(seconds=60),
        )
        self.assertEqual(
            extra["heal_stranded_captures"]["schedule"].run_every,
            timedelta(seconds=60),
        )

    def test_a_fresh_entry_still_fires_at_the_wall_clock_slot(self):
        # A beat restart installs fresh entries; crontab anchoring means
        # the next fire is the next wall-clock slot, never restart+interval.
        extra = settings.CELERY_BEAT_EXTRA_SCHEDULE
        when = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
        expected = {
            "reconcile_payments": (6, 1, 10, 11),
            "sweep_refund_reservations": (6, 2, 3, 23),
            "purge_payment_events": (6, 2, 3, 37),
        }
        for key, want in expected.items():
            with self.subTest(key=key):
                schedule = extra[key]["schedule"]
                with mock.patch.object(schedule, "nowfun", return_value=when):
                    remaining = schedule.remaining_estimate(when).total_seconds()
                fire = when + timedelta(seconds=remaining)
                self.assertEqual((fire.month, fire.day, fire.hour, fire.minute), want)

    def test_setting_defaults_are_the_hand_written_literals(self):
        self.assertEqual(settings.CELERY_BEAT_HELD_CAPTURE_RECONCILE_SECONDS, 60)
        self.assertEqual(settings.CELERY_BEAT_STRAND_HEAL_SECONDS, 60)
        self.assertEqual(settings.STRAND_HEAL_MIN_AGE_SECONDS, 300)
        self.assertEqual(settings.STRAND_HEAL_PROBE_BATCH, 25)
        self.assertEqual(settings.CELERY_BEAT_PURGE_HOUR, 3)
        self.assertEqual(settings.PAYMENT_EVENT_RETENTION_DAYS, 30)
        self.assertEqual(settings.RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS, 900)

    def test_every_extra_task_is_registered_and_callable(self):
        celery_app.loader.import_default_modules()
        for key, dotted in EXPECTED_EXTRA_TASKS.items():
            with self.subTest(key=key):
                self.assertIn(dotted, celery_app.tasks)
                self.assertEqual(celery_app.tasks[dotted].name, dotted)
                self.assertTrue(callable(celery_app.tasks[dotted].run))


class ExtraScheduleEnvOverrideTests(SimpleTestCase):
    _SNIPPET = (
        "import config.settings as s; "
        "print('PURGE_HOUR', s.CELERY_BEAT_PURGE_HOUR); "
        "print('RETENTION', s.PAYMENT_EVENT_RETENTION_DAYS); "
        "print('BACKLOG', s.RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS); "
        "print('RECONCILE_MIN', sorted(s.CELERY_BEAT_EXTRA_SCHEDULE['reconcile_payments']['schedule'].minute)); "
        "print('SWEEP_HOUR', sorted(s.CELERY_BEAT_EXTRA_SCHEDULE['sweep_refund_reservations']['schedule'].hour)); "
        "print('PURGE_HOUR_SET', sorted(s.CELERY_BEAT_EXTRA_SCHEDULE['purge_payment_events']['schedule'].hour))"
    )

    def test_env_overrides_are_respected(self):
        from tests.test_settings_security import _DEV_ENV, run_settings_import

        res = run_settings_import(
            {
                **_DEV_ENV,
                "CELERY_BEAT_PURGE_HOUR": "5",
                "PAYMENT_EVENT_RETENTION_DAYS": "7",
                "RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS": "123",
            },
            snippet=self._SNIPPET,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("PURGE_HOUR 5", res.stdout)
        self.assertIn("RETENTION 7", res.stdout)
        self.assertIn("BACKLOG 123", res.stdout)
        self.assertIn("RECONCILE_MIN [11]", res.stdout)
        self.assertIn("SWEEP_HOUR [5]", res.stdout)
        self.assertIn("PURGE_HOUR_SET [5]", res.stdout)

    def test_defaults_without_env(self):
        from tests.test_settings_security import _DEV_ENV, run_settings_import

        res = run_settings_import(dict(_DEV_ENV), snippet=self._SNIPPET)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("PURGE_HOUR 3", res.stdout)
        self.assertIn("RETENTION 30", res.stdout)
        self.assertIn("BACKLOG 900", res.stdout)
        self.assertIn("RECONCILE_MIN [11]", res.stdout)
        self.assertIn("SWEEP_HOUR [3]", res.stdout)
        self.assertIn("PURGE_HOUR_SET [3]", res.stdout)


class TaskCallableTests(SimpleTestCase):
    # The money-budget decorator sets the session before the task body.
    databases = {"default"}

    def test_reconcile_task_reaches_its_command(self):
        with mock.patch.object(ops_tasks, "call_command") as mocked:
            ops_tasks.reconcile_payments()
        mocked.assert_called_once_with("reconcile_payments", verbosity=0)

    def test_sweep_task_reaches_its_command(self):
        with mock.patch.object(orders_tasks, "call_command") as mocked:
            orders_tasks.sweep_refund_reservations()
        mocked.assert_called_once_with("sweep_refund_reservations", verbosity=0)

    def test_purge_task_passes_the_literal_retention_default(self):
        with mock.patch.object(orders_tasks, "call_command") as mocked:
            orders_tasks.purge_payment_events()
        mocked.assert_called_once_with("purge_payment_events", days=30, verbosity=0)

    def test_purge_task_reads_the_retention_setting_at_call_time(self):
        with override_settings(PAYMENT_EVENT_RETENTION_DAYS=7):
            with mock.patch.object(orders_tasks, "call_command") as mocked:
                orders_tasks.purge_payment_events()
        mocked.assert_called_once_with("purge_payment_events", days=7, verbosity=0)

    def test_drain_task_still_drains_and_then_checks_the_backlog(self):
        with mock.patch.object(orders_tasks, "call_command") as mocked:
            with mock.patch.object(
                alerts, "check_recorded_capture_backlog", return_value=False
            ) as check:
                orders_tasks.drain_recorded_captures()
        mocked.assert_called_once_with("drain_recorded_captures", verbosity=0)
        check.assert_called_once_with()


class ReconcileTaskReadOnlyTests(ApiTestCase):
    def test_reconcile_task_runs_the_detector_and_writes_nothing(self):
        buyer = self.make_user("buyer")
        order = Order.objects.create(
            user=buyer,
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="confirmed",
            payment_status="captured",
            payment_method="prepaid",
            total_amount=Decimal("900.00"),
            paid_at=NOW,
            razorpay_order_id="order_TEST1",
            razorpay_payment_id="pay_TEST1",
        )
        client = self.razorpay_mock()
        client.payment.all.return_value = {"items": []}
        client.refund.all.return_value = {"items": []}
        client.payment.fetch.return_value = {
            "id": "pay_TEST1",
            "order_id": "order_TEST1",
            "status": "captured",
            "amount": 90000,
            "currency": "INR",
        }
        with mock.patch.object(
            dj_timezone, "now", return_value=NOW + timedelta(minutes=5)
        ):
            before = (
                Order.objects.count(),
                Refund.objects.count(),
                PaymentEvent.objects.count(),
            )
            ops_tasks.reconcile_payments()
            after = (
                Order.objects.count(),
                Refund.objects.count(),
                PaymentEvent.objects.count(),
            )
        self.assertEqual(before, after)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.total_amount, Decimal("900.00"))
        self.assertEqual(order.razorpay_payment_id, "pay_TEST1")
        # The detector actually ran against the fake gateway.
        self.assertTrue(client.payment.all.called)
        self.assertTrue(client.payment.fetch.called)


class SweepAndPurgeTaskEffectTests(TestCase):
    def test_sweep_task_settles_a_lapsed_reservation(self):
        order = Order.objects.create(
            full_name="Buyer Person",
            phone="9876543210",
            guest_email="guest@example.test",
            guest_token="guest-token-slice-d",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("900.00"),
        )
        refund = Refund.objects.create(
            order=order,
            amount=Decimal("100.00"),
            reason="Damaged in transit",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PENDING,
            reserved_until=dj_timezone.now() - timedelta(seconds=1),
        )
        orders_tasks.sweep_refund_reservations()
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.FAILED)
        self.assertEqual(refund.failure_code, "reservation_expired")

    def _event(self, event_id, age):
        event = PaymentEvent.objects.create(
            event_id=event_id,
            event_type="payment.captured",
            payload={},
            outcome=PaymentEvent.Outcome.APPLIED,
        )
        PaymentEvent.objects.filter(pk=event.pk).update(
            created_at=dj_timezone.now() - age
        )
        return event

    def test_purge_task_deletes_only_past_the_thirty_day_retention(self):
        old = self._event("evt_SLICE_D_OLD", timedelta(days=31))
        fresh = self._event("evt_SLICE_D_FRESH", timedelta(days=10))
        orders_tasks.purge_payment_events()
        self.assertFalse(PaymentEvent.objects.filter(pk=old.pk).exists())
        self.assertTrue(PaymentEvent.objects.filter(pk=fresh.pk).exists())


class BacklogAgeAlertTests(TestCase):
    def setUp(self):
        mail.outbox.clear()
        caches["alerts"].clear()
        self._override = override_settings(
            ALERT_RECIPIENTS="staff@x.com",
            RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS=600,
        )
        self._override.enable()

    def tearDown(self):
        self._override.disable()
        mail.outbox.clear()
        caches["alerts"].clear()

    def _event(
        self,
        event_id,
        age_seconds,
        *,
        event_type="payment.captured",
        outcome=None,
    ):
        event = PaymentEvent.objects.create(
            event_id=event_id,
            event_type=event_type,
            payload={},
            outcome=outcome or PaymentEvent.Outcome.RECORDED,
            order=Order.objects.create(
                user=User.objects.create_user(event_id), total_amount=10
            ),
        )
        PaymentEvent.objects.filter(pk=event.pk).update(
            created_at=NOW - timedelta(seconds=age_seconds)
        )
        event.refresh_from_db()
        return event

    def test_fresh_recorded_capture_does_not_fire(self):
        self._event("evt_BACKLOG_FRESH", 599)
        self.assertFalse(alerts.check_recorded_capture_backlog(now=NOW))
        self.assertEqual(len(mail.outbox), 0)

    def test_exactly_at_threshold_does_not_fire(self):
        self._event("evt_BACKLOG_EXACT", 600)
        self.assertFalse(alerts.check_recorded_capture_backlog(now=NOW))
        self.assertEqual(len(mail.outbox), 0)

    def test_one_second_past_threshold_fires(self):
        self._event("evt_BACKLOG_STALE", 601)
        self.assertTrue(alerts.check_recorded_capture_backlog(now=NOW))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["staff@x.com"])
        self.assertEqual(mail.outbox[0].subject, "Recorded capture backlog alert")
        self.assertIn("evt_BACKLOG_STALE", mail.outbox[0].body)
        self.assertIn("1 recorded payment capture(s)", mail.outbox[0].body)
        self.assertIn("600 seconds", mail.outbox[0].body)
        self.assertIn(
            "- evt_BACKLOG_STALE recorded at 2026-12-11 11:49:59",
            mail.outbox[0].body.splitlines(),
        )

    def test_no_recipients_returns_false_and_sends_nothing(self):
        self._event("evt_BACKLOG_NORECIP", 3600)
        with override_settings(ALERT_RECIPIENTS=""):
            self.assertFalse(alerts.check_recorded_capture_backlog(now=NOW))
        self.assertEqual(len(mail.outbox), 0)

    def test_non_capture_and_applied_rows_never_fire(self):
        self._event(
            "evt_BACKLOG_REFUND",
            3600,
            event_type="refund.processed",
        )
        self._event(
            "evt_BACKLOG_APPLIED",
            3600,
            outcome=PaymentEvent.Outcome.APPLIED,
        )
        self.assertFalse(alerts.check_recorded_capture_backlog(now=NOW))
        self.assertEqual(len(mail.outbox), 0)

    def test_every_stale_row_is_named_in_the_one_alert(self):
        self._event("evt_BACKLOG_ONE", 601)
        self._event("evt_BACKLOG_TWO", 7200)
        self.assertTrue(alerts.check_recorded_capture_backlog(now=NOW))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("evt_BACKLOG_ONE", mail.outbox[0].body)
        self.assertIn("evt_BACKLOG_TWO", mail.outbox[0].body)


class DeadlockExhaustionVisibilityTests(SimpleTestCase):
    def test_exhaustion_logs_one_error_with_subject_and_no_exc_info(self):
        calls = []

        def fn_sale(subject):
            calls.append(subject)
            raise OperationalError("deadlock detected (40P01)")

        with self.assertLogs("orders.inventory", level="ERROR") as captured:
            with self.assertRaises(OperationalError):
                with_deadlock_retries(fn_sale, SimpleNamespace(pk=42), attempts=3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(captured.records), 1)
        record = captured.records[0]
        self.assertEqual(record.levelno, 40)  # logging.ERROR
        self.assertEqual(
            record.getMessage(),
            "Sale commit deadlock retries exhausted for fn_sale "
            "subject=42 after 3 attempt(s): deadlock detected (40P01)",
        )
        # No exc_info: an OperationalError exc_info would be denylisted by
        # common.sentry; a plain ERROR log record is reported instead.
        self.assertIsNone(record.exc_info)

    def test_exhaustion_without_a_subject_arg_logs_subject_none(self):
        def fn_sale():
            raise OperationalError("deadlock detected")

        with self.assertLogs("orders.inventory", level="ERROR") as captured:
            with self.assertRaises(OperationalError):
                with_deadlock_retries(fn_sale, attempts=1)
        self.assertEqual(len(captured.records), 1)
        self.assertEqual(
            captured.records[0].getMessage(),
            "Sale commit deadlock retries exhausted for fn_sale "
            "subject=None after 1 attempt(s): deadlock detected",
        )

    def test_exhaustion_for_a_callable_without_a_name_uses_the_default(self):
        class SaleFn:
            def __call__(self, subject):
                raise OperationalError("deadlock detected")

        with self.assertLogs("orders.inventory", level="ERROR") as captured:
            with self.assertRaises(OperationalError):
                with_deadlock_retries(SaleFn(), SimpleNamespace(pk=7), attempts=2)
        self.assertEqual(len(captured.records), 1)
        self.assertEqual(
            captured.records[0].getMessage(),
            "Sale commit deadlock retries exhausted for callable "
            "subject=7 after 2 attempt(s): deadlock detected",
        )

    def test_non_deadlock_operational_error_logs_no_error(self):
        calls = []

        def fn_sale():
            calls.append(1)
            raise OperationalError("connection refused")

        with self.assertNoLogs("orders.inventory", level="ERROR"):
            with self.assertRaises(OperationalError):
                with_deadlock_retries(fn_sale, attempts=3)
        self.assertEqual(len(calls), 1)

    def test_transient_deadlock_then_success_logs_no_error(self):
        calls = []

        def fn_sale():
            calls.append(1)
            if len(calls) == 1:
                raise OperationalError("deadlock detected")
            return "sold"

        with self.assertNoLogs("orders.inventory", level="ERROR"):
            self.assertEqual(with_deadlock_retries(fn_sale, attempts=3), "sold")
        self.assertEqual(len(calls), 2)

    def test_sentry_still_denies_operational_error_but_not_a_log_event(self):
        guard = build_before_send()
        exc = OperationalError("deadlock detected")
        hint = {"exc_info": (OperationalError, exc, None)}
        event = {"exception": {"values": [{"type": "OperationalError"}]}}
        self.assertIsNone(guard(event, hint))
        log_event = {"message": "Sale commit deadlock retries exhausted for fn_sale"}
        self.assertIs(guard(log_event), log_event)
