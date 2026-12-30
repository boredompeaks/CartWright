import base64
import io
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.core.checks import run_checks
from django.core.management import call_command
from django.core.management.base import SystemCheckError
from django.db import connection, models
from django.template import RequestContext, Template
from django.test import (
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
    tag,
)
from django.test.client import RequestFactory
from django.utils import timezone

from common.roles import (
    ROLE_ADMIN,
    ROLE_CATALOGUE,
    ROLE_FINANCE,
    ROLE_INVENTORY,
    ROLE_MARKETING,
    ROLE_SUPPORT,
)
from common.testing import ApiTestCase
from ops import alerts
from ops import services as ops_services
from ops.health_probe import public_health
from ops.services import REVENUE_STATUSES, get_health, get_sales_series, get_stats

TEST_PASSWORD = "S3cure-Passphrase!"

# 1x1 transparent PNG so the logo ImageField stores a real image
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)

# The staff health payload's exact check set; extended, never loosened.
STAFF_HEALTH_CHECKS = {
    "database",
    "media_writable",
    "shipping_configured",
    "smtp_configured",
    "razorpay_mode",
    "alert_recipients_configured",
    "error_tracking_enabled",
    "notification_outbox_healthy",
    "notification_dead_letters",
    "notification_dead_letter_outbox",
    "notification_dead_letter_intents",
    "notification_pending_intents",
    "notification_failed_backoff",
    "notification_expired_undelivered",
    "notification_oldest_pending_intent_age_seconds",
    "catalogue_breaker_state",
    "catalogue_search_breaker_state",
    "catalogue_latency_ms",
    "catalogue_served",
    "catalogue_shed",
    "catalogue_cache_hits",
    "catalogue_cache_misses",
    "catalogue_degraded",
}


@tag("ops")
class HealthEndpointTests(ApiTestCase):
    def test_health_public_body_holds_only_deploy_relevant_checks(self):
        """Both key sets are pinned exactly: a future check must not slip onto the public body by default (whitelist, not blacklist)."""
        res = self.client.get("/health/")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(set(data), {"status", "checks", "load"})
        self.assertEqual(data["status"], "ok")
        self.assertEqual(
            set(data["checks"]),
            {
                "database",
                "media_writable",
                "shipping_configured",
                "notification_outbox_healthy",
            },
        )
        self.assertTrue(data["checks"]["database"])
        self.assertTrue(data["checks"]["media_writable"])
        self.assertTrue(data["checks"]["notification_outbox_healthy"])
        for key in (
            "pending_orders",
            "carts",
            "low_stock",
            "out_of_stock",
            "low_stock_threshold",
            "stock_alert_checked",
        ):
            with self.subTest(top_level=key):
                self.assertNotIn(key, data)
        # The S2 gate rides publicly as a bool only: every count/age stays staff-only.
        for key in (
            "razorpay_mode",
            "smtp_configured",
            "notification_dead_letters",
            "notification_dead_letter_outbox",
            "notification_dead_letter_intents",
            "notification_pending_intents",
            "notification_failed_backoff",
            "notification_expired_undelivered",
            "notification_oldest_pending_intent_age_seconds",
        ):
            with self.subTest(check=key):
                self.assertNotIn(key, data["checks"])

    def test_health_degraded_when_media_root_unwritable(self):
        tmp = Path(tempfile.mkdtemp())
        blocker = tmp / "blocker"
        blocker.write_text("a file, not a directory", encoding="utf-8")

        with override_settings(MEDIA_ROOT=blocker / "media"):
            res = self.client.get("/health/")

        self.assertEqual(res.status_code, 503, res.json())
        data = res.json()
        self.assertEqual(data["status"], "degraded")
        self.assertFalse(data["checks"]["media_writable"])
        self.assertTrue(data["checks"]["database"])

    def test_health_degraded_when_database_unavailable(self):
        from unittest.mock import patch

        from orders.models import Order

        with patch.object(Order.objects, "filter", side_effect=Exception("db gone")):
            data = get_health()

        self.assertEqual(data["status"], "degraded")
        self.assertFalse(data["checks"]["database"])
        self.assertIsNone(data["pending_orders"])
        self.assertIsNone(data["carts"])
        self.assertEqual(data["low_stock"], 0)
        self.assertEqual(data["out_of_stock"], 0)

    def test_health_shipping_operational_error_is_degraded_not_500(self):
        # PR201-delta2: fresh DB has no shipping table; OperationalError only, others stay loud.
        from unittest.mock import patch

        from django.db import OperationalError

        with patch.object(
            ops_services,
            "_shipping_configured",
            side_effect=OperationalError("no such table: shipping_shippingmethod"),
        ):
            data = get_health()
        self.assertFalse(data["checks"]["shipping_configured"])
        with patch.object(
            ops_services, "_shipping_configured", side_effect=RuntimeError("boom")
        ):
            with self.assertRaises(RuntimeError):
                get_health()

    def _outbox_row(self, due_seconds_ago=0, status="pending", tag="row"):
        from common.models import NotificationOutbox

        row = NotificationOutbox.objects.create(
            event_type="order.paid",
            dedup_key=f"health-{tag}-{status}-{due_seconds_ago}-{timezone.now().isoformat()}",
            payload={},
            status=status,
        )
        NotificationOutbox.objects.filter(pk=row.pk).update(
            next_attempt_at=timezone.now() - timedelta(seconds=due_seconds_ago)
        )
        return row

    def _stamp_drain(self, seconds_ago=0):
        from common.models import NotificationDrainHeartbeat

        NotificationDrainHeartbeat.stamp(
            timezone.now() - timedelta(seconds=seconds_ago)
        )

    def _intent_row(self, age_seconds=0, claimed_until=None, tag="intent"):
        from common.models import NotificationIntent

        intent = NotificationIntent.objects.create(
            event_type="order.paid",
            dedup_key=f"health-{tag}-{timezone.now().isoformat()}",
            claimed_until=claimed_until,
        )
        # created_at is auto_now_add, so age is set by an explicit update.
        NotificationIntent.objects.filter(pk=intent.pk).update(
            created_at=timezone.now() - timedelta(seconds=age_seconds)
        )
        return intent

    def _backdate_heartbeat_migration(self, seconds_ago):
        from django.db.migrations.recorder import MigrationRecorder

        updated = MigrationRecorder.Migration.objects.filter(
            app="common", name="0020_notificationdrainheartbeat"
        ).update(applied=timezone.now() - timedelta(seconds=seconds_ago))
        self.assertEqual(updated, 1)

    def test_health_ok_when_outbox_empty_or_fresh(self):
        # Semantics updated for #122 C4 Option A (heartbeat liveness): an
        # empty outbox is healthy HERE because no drain stamp exists yet and
        # the heartbeat migration was applied within the fresh-deploy grace
        # (this test DB was created moments ago) -- the first drain simply
        # has not run. Empty alone no longer proves liveness: a stale stamp
        # degrades even with no rows (see
        # test_health_degraded_when_drain_stamp_stale_and_outbox_empty).
        self.assertEqual(get_health()["status"], "ok")
        self._outbox_row(due_seconds_ago=299, tag="fresh")
        data = get_health()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["checks"]["notification_outbox_healthy"])

    def test_health_ok_when_drain_stamp_fresh_and_outbox_empty(self):
        # Five beat ticks at the 60s default is the stale window: 299s is
        # inside it (the mirror of the stale pin's 301s).
        self._stamp_drain(seconds_ago=299)
        data = get_health()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["checks"]["notification_outbox_healthy"])

    def test_health_degraded_when_drain_stamp_stale_and_outbox_empty(self):
        # The #122 C4 hole: pipeline dead, outbox empty, used to read ok.
        self._stamp_drain(seconds_ago=301)
        res = self.client.get("/health/")
        self.assertEqual(res.status_code, 503, res.json())
        data = res.json()
        self.assertEqual(data["status"], "degraded")
        self.assertEqual(set(data), {"status", "checks", "load"})
        staff = get_health()
        self.assertFalse(staff["checks"]["notification_outbox_healthy"])

    def test_health_ok_for_minute_cron_with_short_celery_interval(self):
        # PR280-devin finding 2: cron drains every minute, but the Celery
        # interval is configured at 10s. A stamp 59s old is a healthy
        # minute-cron pipeline (the next drain is due within a second);
        # five Celery ticks (50s) would 503 between successful drains, so
        # the declared cron cadence governs the expiry (5 * 60s).
        self._stamp_drain(seconds_ago=59)
        with override_settings(
            CELERY_BEAT_DRAIN_OUTBOX_SECONDS=10,
            NOTIFICATION_DRAIN_INTERVAL_SECONDS=60,
        ):
            res = self.client.get("/health/")
            staff = get_health()
        self.assertEqual(res.status_code, 200, res.json())
        self.assertEqual(res.json()["status"], "ok")
        self.assertTrue(staff["checks"]["notification_outbox_healthy"])

    def test_health_degraded_when_stamp_older_than_five_cron_intervals(self):
        # The declared cadence is a window, not a blanket pass: five missed
        # minute-cron drains (301s) still degrade even with celery=10 set.
        self._stamp_drain(seconds_ago=301)
        with override_settings(
            CELERY_BEAT_DRAIN_OUTBOX_SECONDS=10,
            NOTIFICATION_DRAIN_INTERVAL_SECONDS=60,
        ):
            data = get_health()
        self.assertEqual(data["status"], "degraded")
        self.assertFalse(data["checks"]["notification_outbox_healthy"])

    def test_health_degraded_when_stamp_older_than_five_celery_ticks_by_default(
        self,
    ):
        # PR280-devin finding 2, Celery side preserved: with no declared
        # cadence the expiry stays five beat ticks of the configured
        # Celery interval (5 * 10s), so 55s without a stamp degrades.
        self._stamp_drain(seconds_ago=55)
        with override_settings(
            CELERY_BEAT_DRAIN_OUTBOX_SECONDS=10,
            NOTIFICATION_DRAIN_INTERVAL_SECONDS=None,
        ):
            data = get_health()
        self.assertEqual(data["status"], "degraded")
        self.assertFalse(data["checks"]["notification_outbox_healthy"])

    def test_health_propagates_unrelated_heartbeat_query_errors(self):
        # PR280-devin finding 1, narrowness: only a confirmed missing
        # heartbeat table takes the compatibility fallback; an unrelated
        # database error stays loud instead of reading healthy.
        from unittest.mock import patch

        from django.db import OperationalError

        from common.models import NotificationDrainHeartbeat

        with patch.object(
            NotificationDrainHeartbeat,
            "last_stamped_at",
            side_effect=OperationalError("connection lost"),
        ):
            with self.assertRaises(OperationalError):
                get_health()

    def test_health_propagates_undefined_column_on_heartbeat_table(self):
        # PR280-delta1 P3-1: SQLSTATE 42703 (missing stamped_at column on a
        # present table) names the table + "does not exist", but a pgcode
        # is trusted exclusively and only 42P01 qualifies -- so it
        # propagates: a partially-migrated schema is a deploy defect that
        # must stay loud, not the absent-table compatibility fallback.
        from unittest.mock import patch

        from django.db import ProgrammingError

        from common.models import NotificationDrainHeartbeat

        class _UndefinedColumn(Exception):
            sqlstate = "42703"

        err = ProgrammingError(
            'column "common_notificationdrainheartbeat"."stamped_at" does not exist'
        )
        err.__cause__ = _UndefinedColumn()
        with patch.object(
            NotificationDrainHeartbeat, "last_stamped_at", side_effect=err
        ):
            with self.assertRaises(ProgrammingError):
                get_health()

    def test_health_degraded_when_stamp_fresh_but_backlog_exceeds_one_batch(self):
        # A fresh stamp proves the drain runs; it must not mask a backlog
        # larger than one pass can claim (existing behavior kept).
        self._stamp_drain(seconds_ago=0)
        with override_settings(NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE=3):
            for i in range(4):
                self._outbox_row(tag=f"fresh-stamp-backlog-{i}")
            data = get_health()
        self.assertEqual(data["status"], "degraded")
        self.assertFalse(data["checks"]["notification_outbox_healthy"])

    def test_health_degraded_when_stamp_fresh_but_row_stale(self):
        self._stamp_drain(seconds_ago=0)
        self._outbox_row(due_seconds_ago=301, tag="fresh-stamp-stale-row")
        data = get_health()
        self.assertEqual(data["status"], "degraded")
        self.assertFalse(data["checks"]["notification_outbox_healthy"])

    def test_health_ok_when_no_stamp_within_grace(self):
        # Fresh-deploy grace, hand literals: grace 300s, heartbeat migration
        # applied 299s ago, no drain has stamped yet -> healthy (no flap
        # before the first drain run).
        from common.models import NotificationDrainHeartbeat

        NotificationDrainHeartbeat.objects.all().delete()
        self._backdate_heartbeat_migration(seconds_ago=299)
        with override_settings(NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS=300):
            data = get_health()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["checks"]["notification_outbox_healthy"])

    def test_health_degraded_when_no_stamp_past_grace(self):
        # Past grace with still no stamp, the pipeline never started:
        # degraded even though the outbox is empty.
        from common.models import NotificationDrainHeartbeat

        NotificationDrainHeartbeat.objects.all().delete()
        self._backdate_heartbeat_migration(seconds_ago=301)
        with override_settings(NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS=300):
            data = get_health()
        self.assertEqual(data["status"], "degraded")
        self.assertFalse(data["checks"]["notification_outbox_healthy"])

    def test_drain_pass_stamps_heartbeat_and_status_only_does_not(self):
        # The stamp is written by a completed drain pass (even an idle one);
        # --status-only sends nothing and must stamp nothing.
        from common import notifications
        from common.models import NotificationDrainHeartbeat

        NotificationDrainHeartbeat.objects.all().delete()
        call_command("drain_notification_outbox", "--status-only", verbosity=0)
        self.assertIsNone(NotificationDrainHeartbeat.last_stamped_at())
        before = timezone.now()
        notifications.drain_notifications()
        stamped_at = NotificationDrainHeartbeat.last_stamped_at()
        self.assertIsNotNone(stamped_at)
        self.assertGreaterEqual(stamped_at, before - timedelta(seconds=1))
        self.assertEqual(get_health()["status"], "ok")

    def test_health_degraded_when_outbox_row_stale(self):
        # Beat drains every 60s by default, so a claimable row still unclaimed
        # 301s after it came due proves worker/beat stale. Public shape pinned.
        self._outbox_row(due_seconds_ago=301, tag="stale")
        res = self.client.get("/health/")
        self.assertEqual(res.status_code, 503, res.json())
        data = res.json()
        self.assertEqual(data["status"], "degraded")
        self.assertEqual(set(data), {"status", "checks", "load"})
        self.assertEqual(
            set(data["checks"]),
            {
                "database",
                "media_writable",
                "shipping_configured",
                "notification_outbox_healthy",
            },
        )
        self.assertFalse(data["checks"]["notification_outbox_healthy"])
        staff = get_health()
        self.assertFalse(staff["checks"]["notification_outbox_healthy"])

    def test_health_probe_dispatches_no_alert_mail_even_when_degraded(self):
        # S3/H3: the probe never sends SMTP; general degraded alerting moved to
        # the worker tick. A stale row makes the real endpoint answer 503, with
        # recipients configured so the pre-fix code would have mailed.
        from unittest import mock

        from common import notifications

        self._outbox_row(due_seconds_ago=301, tag="no-side-effect")
        with override_settings(ALERT_RECIPIENTS="ops@example.test"):
            with mock.patch.object(notifications, "send_email") as send:
                res = self.client.get("/health/")
        self.assertEqual(res.status_code, 503, res.json())
        send.assert_not_called()

    def test_health_degraded_when_backlog_exceeds_one_drain_batch(self):
        with override_settings(NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE=3):
            for i in range(3):
                self._outbox_row(tag=f"at-limit-{i}")
            self.assertEqual(get_health()["status"], "ok")
            self._outbox_row(tag="over-limit")
            data = get_health()
        self.assertEqual(data["status"], "degraded")
        self.assertFalse(data["checks"]["notification_outbox_healthy"])

    def test_health_backed_off_failed_row_is_not_stale_evidence(self):
        # A FAILED row inside its retry backoff is not claimable, so its age
        # says nothing about the worker; only past-due rows do.
        row = self._outbox_row(status="failed", tag="backoff")
        from common.models import NotificationOutbox

        NotificationOutbox.objects.filter(pk=row.pk).update(
            next_attempt_at=timezone.now() + timedelta(hours=1)
        )
        # A due FAILED row is claimable retry-in-progress, not backoff: the
        # backoff count must key on next_attempt_at, not just the status.
        self._outbox_row(status="failed", tag="failed-due")
        data = get_health()
        self.assertEqual(data["status"], "ok")
        # S2 reports it without gating on it.
        self.assertEqual(data["checks"]["notification_failed_backoff"], 1)
        self.assertTrue(data["checks"]["notification_outbox_healthy"])

    def test_health_degraded_when_pending_intent_aged_past_five_ticks(self):
        # Hand literals at the 60s beat default: five ticks = 300s. An unleased
        # PENDING intent older than that is a replay that silently stopped.
        self._intent_row(age_seconds=301, tag="aged-intent")
        res = self.client.get("/health/")
        self.assertEqual(res.status_code, 503, res.json())
        self.assertFalse(res.json()["checks"]["notification_outbox_healthy"])
        staff = get_health()
        self.assertEqual(staff["status"], "degraded")
        self.assertEqual(staff["checks"]["notification_pending_intents"], 1)
        self.assertGreaterEqual(
            staff["checks"]["notification_oldest_pending_intent_age_seconds"], 301
        )

    def test_health_ok_when_pending_intent_within_five_ticks(self):
        # The mirror boundary: 299s is inside the window, so a fresh intent
        # does not degrade (the existing count-only pin, now age-aware).
        self._intent_row(age_seconds=299, tag="fresh-intent")
        data = get_health()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["checks"]["notification_outbox_healthy"])
        self.assertEqual(data["checks"]["notification_pending_intents"], 1)

    def test_health_ok_when_aged_pending_intent_has_live_lease(self):
        # A live claim means replay is working on it: age alone is not stall
        # evidence, so the gate must require an expired/absent lease.
        self._intent_row(
            age_seconds=301,
            claimed_until=timezone.now() + timedelta(seconds=60),
            tag="leased-intent",
        )
        data = get_health()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["checks"]["notification_outbox_healthy"])
        self.assertEqual(data["checks"]["notification_pending_intents"], 1)
        self.assertEqual(
            data["checks"]["notification_oldest_pending_intent_age_seconds"], 0
        )

    def test_health_degraded_when_pending_intent_lease_expired(self):
        # A claim whose lease lapsed (worker died mid-replay) is aged evidence
        # again: claimed_until <= now counts, not just NULL.
        self._intent_row(
            age_seconds=301,
            claimed_until=timezone.now() - timedelta(seconds=10),
            tag="lost-lease-intent",
        )
        data = get_health()
        self.assertEqual(data["status"], "degraded")
        self.assertFalse(data["checks"]["notification_outbox_healthy"])

    def test_health_degraded_when_undelivered_row_expired(self):
        # A PENDING row past expires_at can never be claimed again: the mail is
        # owed but unsendable, so it is visible AND gating (R4 count half).
        from common.models import NotificationOutbox

        row = self._outbox_row(status="pending", tag="expired-pending")
        NotificationOutbox.objects.filter(pk=row.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        res = self.client.get("/health/")
        self.assertEqual(res.status_code, 503, res.json())
        self.assertFalse(res.json()["checks"]["notification_outbox_healthy"])
        staff = get_health()
        self.assertEqual(staff["status"], "degraded")
        self.assertEqual(staff["checks"]["notification_expired_undelivered"], 1)

    def test_health_expired_terminal_rows_are_not_undelivered(self):
        # SENT already sent and DEAD is terminal: only PENDING/FAILED past the
        # window are owed-but-unsendable. DEAD stays visible in its own bucket.
        from common.models import NotificationOutbox

        for status in ("sent", "dead"):
            row = self._outbox_row(status=status, tag=f"expired-{status}")
            NotificationOutbox.objects.filter(pk=row.pk).update(
                expires_at=timezone.now() - timedelta(seconds=1)
            )
        data = get_health()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["checks"]["notification_expired_undelivered"], 0)
        self.assertEqual(data["checks"]["notification_dead_letter_outbox"], 1)
        self.assertEqual(data["checks"]["notification_dead_letters"], 1)

    def test_razorpay_mode_reported_from_key_prefix(self):
        cases = {
            "rzp_test_abc": "test",
            "rzp_live_abc": "live",
            "": "unset",
            "weird": "unset",
        }
        for key, expected in cases.items():
            with self.subTest(key=key or "<empty>"):
                with override_settings(RAZORPAY_KEY_ID=key or None):
                    data = get_health()
                self.assertEqual(data["checks"]["razorpay_mode"], expected)


@tag("ops")
class HealthEndpointPreHeartbeatSchemaTests(TransactionTestCase):
    """PR280-devin finding 1: a DB migrated only through common.0019 has
    neither the heartbeat table nor its migration record."""

    def _migrate(self, targets):
        from django.db.migrations.executor import MigrationExecutor

        MigrationExecutor(connection).migrate(targets)

    def _leaves(self):
        from django.db.migrations.executor import MigrationExecutor

        return MigrationExecutor(connection).loader.graph.leaf_nodes()

    def test_health_view_ok_on_pre_heartbeat_schema(self):
        # Previous schema (common at 0019), empty outbox, actual /health/
        # view: the pre-heartbeat empty-is-healthy fallback must answer
        # 200 ok, not 500 on the missing heartbeat table. Fails on main
        # (ProgrammingError: relation does not exist) by construction.
        # PR280-delta1 P3-2: the short-circuit itself is pinned -- the
        # heartbeat model must never be queried on this schema (patching
        # it to raise makes removing the `applied_at is None` return
        # fail, even though the narrow missing-table fallback would
        # otherwise mask the query error).
        from unittest.mock import patch

        from common.models import NotificationDrainHeartbeat, NotificationOutbox

        try:
            self._migrate([("common", "0019_notificationintent_claimed_until")])
            self.assertEqual(NotificationOutbox.objects.count(), 0)
            with patch.object(
                NotificationDrainHeartbeat,
                "last_stamped_at",
                side_effect=AssertionError("heartbeat queried on pre-0020 schema"),
            ) as stamped:
                public_health.reset()
                res = self.client.get("/health/")
            stamped.assert_not_called()
        finally:
            self._migrate(self._leaves())
        self.assertEqual(res.status_code, 200, res.content[:200])
        self.assertEqual(res.json()["status"], "ok")


class HealthDetailSchemaTests(SimpleTestCase):
    """The declared staff-health schema must admit every value get_health emits."""

    def test_checks_admit_the_catalogue_latency_float(self):
        import jsonschema

        from ops.views import _HEALTH_DETAIL_SCHEMA

        checks = _HEALTH_DETAIL_SCHEMA["properties"]["checks"]
        # catalogue_latency_ms is a rounded EWMA float.
        jsonschema.validate({"catalogue_latency_ms": 123.4}, checks)
        # An integral value matches both `integer` and `number`, which `oneOf`
        # rejects: `number` must replace `integer`, not join it.
        jsonschema.validate({"catalogue_latency_ms": 0.0}, checks)
        jsonschema.validate({"catalogue_latency_ms": 7}, checks)


@tag("ops")
class StaffHealthEndpointTests(ApiTestCase):
    URL = "/api/v1/admin/health/"

    @staticmethod
    def _role_user(username, role):
        from django.contrib.auth.models import Group

        user = User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )
        user.groups.add(Group.objects.get_or_create(name=role)[0])
        return user

    def test_anonymous_is_403_in_the_uniform_envelope(self):
        res = self.client.get(self.URL)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data["code"], "permission_denied")
        self.assertIn("error", res.data)
        self.assertIn("details", res.data)

    def test_non_grantee_staff_roles_get_403(self):
        for role in (ROLE_SUPPORT, ROLE_CATALOGUE, ROLE_INVENTORY):
            with self.subTest(role=role):
                client = self.fresh_client()
                client.force_authenticate(self._role_user(f"denied-{role}", role))
                res = client.get(self.URL)
                self.assertEqual(res.status_code, 403)
                self.assertEqual(res.data["code"], "permission_denied")

    def test_reports_read_roles_receive_the_full_payload(self):
        for role in (ROLE_FINANCE, ROLE_MARKETING, ROLE_ADMIN):
            with self.subTest(role=role):
                client = self.fresh_client()
                client.force_authenticate(self._role_user(f"reader-{role}", role))
                res = client.get(self.URL)
                self.assertEqual(res.status_code, 200, res.data)
                data = res.data
                self.assertEqual(data["status"], "ok")
                self.assertEqual(
                    set(data["checks"]),
                    STAFF_HEALTH_CHECKS,
                )
                for key in (
                    "pending_orders",
                    "carts",
                    "low_stock",
                    "out_of_stock",
                    "low_stock_threshold",
                    "stock_alert_checked",
                ):
                    with self.subTest(moved=key):
                        self.assertIn(key, data)

    def test_health_detail_reports_both_flags_as_booleans_only(self):
        # T-20261118-010: the retest needs a boolean surface for the two
        # channels that fail closed; values (DSN, addresses) stay out of it.
        client = self.fresh_client()
        client.force_authenticate(self._role_user("config-reader", ROLE_FINANCE))
        with override_settings(
            ALERT_RECIPIENTS="ops@example.test,oncall@example.test",
            ERROR_TRACKING_ENABLED=True,
        ):
            res = client.get(self.URL)
        self.assertEqual(res.status_code, 200, res.data)
        checks = res.data["checks"]
        self.assertIn("alert_recipients_configured", checks)
        self.assertIn("error_tracking_enabled", checks)
        self.assertIsInstance(checks["alert_recipients_configured"], bool)
        self.assertIsInstance(checks["error_tracking_enabled"], bool)
        self.assertTrue(checks["alert_recipients_configured"])
        self.assertTrue(checks["error_tracking_enabled"])
        for leaked in ("ops@example.test", "oncall@example.test", "SENTRY_DSN"):
            with self.subTest(leaked=leaked):
                self.assertNotIn(leaked, str(res.data))

    def test_admission_counters_are_reported(self):
        from common.admission import CLASSES

        client = self.fresh_client()
        client.force_authenticate(self._role_user("admission-reader", ROLE_FINANCE))
        res = client.get(self.URL)
        self.assertEqual(res.status_code, 200, res.data)
        admission = res.data["admission"]
        self.assertEqual(
            set(admission),
            {
                "limit",
                "min_limit",
                "max_limit",
                "reserved",
                "ordinary_limit",
                "inflight",
                "waiters",
                "max_waiters",
                "expired",
                "latency_ms",
                "p99_ms",
                "queue_delay_ms",
                "adjustments",
                "by_class",
                "admitted",
                "rejected",
                "shed",
                "completed",
                "cpu_cores",
            },
        )
        for key in ("by_class", "admitted", "rejected", "shed", "completed"):
            self.assertEqual(set(admission[key]), set(CLASSES))
        self.assertIsInstance(admission["inflight"], int)
        self.assertIsInstance(admission["limit"], int)
        self.assertGreaterEqual(admission["cpu_cores"], 1)

    def test_admission_counters_render_with_admission_disabled_at_the_thread_cap(self):
        # PR364-r2: the off switch must not 500 staff health when the cap
        # equals the thread pool; the snapshot is still served.
        from common.admission import reset_admission_controller

        client = self.fresh_client()
        client.force_authenticate(self._role_user("disabled-reader", ROLE_FINANCE))
        reset_admission_controller()
        try:
            with override_settings(
                ADMISSION_ENABLED=False,
                ADMISSION_MIN_SLOTS=2,
                ADMISSION_MAX_SLOTS=8,
                ADMISSION_INITIAL_SLOTS=4,
                GUNICORN_THREADS=4,
            ):
                res = client.get(self.URL)
        finally:
            reset_admission_controller()
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["admission"]["limit"], 4)

    def test_health_counts_pending_orders_and_carts(self):
        from cart.models import Cart

        Cart.objects.create(session_id="s1")
        Cart.objects.create(session_id="s2")
        buyer = self.make_user("buyer")
        from decimal import Decimal

        from orders.models import Order

        Order.objects.create(
            user=buyer,
            full_name="a",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            status="pending",
            total_amount=Decimal("10.00"),
        )
        self.client.force_authenticate(self._role_user("counter", ROLE_FINANCE))
        data = self.client.get(self.URL).json()
        self.assertEqual(data["pending_orders"], 1)
        self.assertEqual(data["carts"], 2)
        self.assertNotIn("pending_orders", self.client.get("/health/").json())


@tag("ops")
class SettingsEndpointTests(ApiTestCase):
    def test_settings_returns_singleton_values(self):

        res = self.client.get("/api/v1/store/config/")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        for key in (
            "support_email",
            "support_phone",
            "whatsapp_number",
            "whatsapp_message",
            "instagram_url",
        ):
            self.assertIn(key, data)

    def test_settings_reflects_admin_edited_values(self):
        from ops.models import SiteSettings

        row = SiteSettings.load()
        row.support_email = "care@maison.example"
        row.support_phone = "+91 90000 00000"
        row.whatsapp_number = "919000000000"
        row.whatsapp_message = "Hi there!"
        row.instagram_url = "https://instagram.com/maison.example"
        row.save()

        data = self.client.get("/api/v1/store/config/").json()
        self.assertEqual(data["support_email"], "care@maison.example")
        self.assertEqual(data["whatsapp_message"], "Hi there!")
        self.assertEqual(data["instagram_url"], "https://instagram.com/maison.example")

    def test_sitesettings_is_a_true_singleton(self):
        from ops.models import SiteSettings

        first = SiteSettings.load()
        second = SiteSettings()
        second.support_email = "x@y.example"
        second.save()  # forces pk=1, overwriting the singleton
        self.assertEqual(SiteSettings.objects.count(), 1)
        self.assertEqual(SiteSettings.load().pk, 1)
        self.assertEqual(first.pk, 1)
        self.assertEqual(str(first), "Site settings")


@tag("ops")
class SiteSettingsIdentityTests(ApiTestCase):
    def test_defaults_for_identity_and_maintenance(self):
        from ops.models import SiteSettings

        row = SiteSettings.load()

        self.assertEqual(row.name, "")
        self.assertFalse(row.logo)
        self.assertEqual(row.locale, settings.LANGUAGE_CODE)
        self.assertFalse(row.maintenance_mode)
        self.assertIsNone(row.return_window_days)
        self.assertEqual(row.resolved_return_window_days(), 30)

    def test_fields_are_shaped_for_their_jobs(self):
        from ops.models import SiteSettings

        name = SiteSettings._meta.get_field("name")
        self.assertIsInstance(name, models.CharField)
        self.assertTrue(name.blank)

        logo = SiteSettings._meta.get_field("logo")
        self.assertIsInstance(logo, models.ImageField)
        self.assertEqual(logo.upload_to, "branding/")
        self.assertTrue(logo.blank)
        self.assertTrue(logo.null)

        locale = SiteSettings._meta.get_field("locale")
        self.assertIsInstance(locale, models.CharField)
        self.assertFalse(locale.blank)
        self.assertEqual(locale.default, settings.LANGUAGE_CODE)

        maintenance = SiteSettings._meta.get_field("maintenance_mode")
        self.assertIsInstance(maintenance, models.BooleanField)
        self.assertIs(maintenance.default, False)

    def test_payload_publishes_identity_and_maintenance_without_a_model_dump(self):
        data = self.client.get("/api/v1/store/config/").json()

        self.assertEqual(
            set(data),
            {
                "support_email",
                "support_phone",
                "whatsapp_number",
                "whatsapp_message",
                "instagram_url",
                "return_window_days",
                "name",
                "logo",
                "locale",
                "maintenance_mode",
            },
        )
        self.assertIsInstance(data["name"], str)
        self.assertEqual(data["locale"], settings.LANGUAGE_CODE)
        self.assertIs(data["maintenance_mode"], False)
        self.assertIsNone(data["logo"])
        self.assertEqual(data["return_window_days"], 30)

    def test_logo_is_null_until_uploaded_and_absolute_after(self):
        from django.core.files.base import ContentFile

        from ops.models import SiteSettings

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with self.settings(MEDIA_ROOT=Path(tmp.name)):
            row = SiteSettings.load()
            self.assertIsNone(self.client.get("/api/v1/store/config/").json()["logo"])
            row.logo.save("wordmark.png", ContentFile(TINY_PNG), save=True)
            data = self.client.get("/api/v1/store/config/").json()

        self.assertEqual(
            data["logo"],
            f"http://testserver{settings.MEDIA_URL}branding/wordmark.png",
        )

    def test_maintenance_flag_round_trips_through_the_payload(self):
        from ops.models import SiteSettings

        self.assertIs(
            self.client.get("/api/v1/store/config/").json()["maintenance_mode"], False
        )

        row = SiteSettings.load()
        row.maintenance_mode = True
        row.save()
        self.assertIs(
            self.client.get("/api/v1/store/config/").json()["maintenance_mode"], True
        )

        row.maintenance_mode = False
        row.save()
        self.assertIs(
            self.client.get("/api/v1/store/config/").json()["maintenance_mode"], False
        )

    def test_identity_does_not_disturb_the_existing_contact_keys(self):
        from ops.models import SiteSettings

        row = SiteSettings.load()
        row.name = "Atelier Test"
        row.locale = "fr"
        row.maintenance_mode = True
        row.save()

        data = self.client.get("/api/v1/store/config/").json()

        self.assertEqual(data["support_email"], "")
        self.assertEqual(data["support_phone"], "")
        self.assertEqual(data["whatsapp_number"], "")
        self.assertEqual(
            data["whatsapp_message"], "Hi! I have a question about a fragrance."
        )
        self.assertEqual(data["instagram_url"], "")
        self.assertEqual(data["return_window_days"], 30)

    def test_publishing_zero_still_means_returns_closed(self):
        from ops.models import SiteSettings

        row = SiteSettings.load()
        row.return_window_days = 0
        row.save()

        self.assertEqual(
            self.client.get("/api/v1/store/config/").json()["return_window_days"], 0
        )


@tag("ops")
class OpsServicesTests(ApiTestCase):
    def _seed_orders(self):
        from decimal import Decimal

        from orders.models import Order

        buyer = self.make_user("buyer")
        amounts = {
            "pending": "100.00",
            "confirmed": "250.00",
            "shipped": "10.50",
            "delivered": "5.25",
            "cancelled": "999.00",
        }
        for status, amount in amounts.items():
            Order.objects.create(
                user=buyer,
                full_name="a",
                phone="1",
                address="a",
                city="c",
                state="s",
                pincode="1",
                status=status,
                total_amount=Decimal(amount),
            )
        self.make_product()

    def test_get_stats_counts_and_revenue(self):
        self._seed_orders()
        stats = get_stats()

        self.assertEqual(stats["users"], User.objects.count())
        self.assertEqual(stats["products"], 1)
        self.assertEqual(stats["orders_total"], 5)
        self.assertEqual(stats["orders_by_status"]["pending"], 1)
        expected = sum(
            Decimal(v)
            for s, v in [
                ("confirmed", "250.00"),
                ("shipped", "10.50"),
                ("delivered", "5.25"),
            ]
        )
        self.assertEqual(REVENUE_STATUSES, ("confirmed", "shipped", "delivered"))
        self.assertEqual(stats["revenue"], str(expected))
        self.assertEqual(len(stats["recent_orders"]), 5)
        self.assertIn("support_email", stats)

    def test_revenue_excludes_tax_while_gmv_stays_gross(self):
        from decimal import Decimal

        from orders.models import Order

        buyer = self.make_user("taxbuyer")
        Order.objects.create(
            user=buyer,
            full_name="a",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            status="confirmed",
            total_amount=Decimal("118.00"),
            tax_amount=Decimal("18.00"),
        )
        with override_settings(TAX_POLICY_ENABLED=True):
            stats = get_stats()
            series = get_sales_series()
        # Revenue is what the merchant keeps; tax is pass-through. GMV stays
        # the customer's gross payable.
        self.assertEqual(stats["revenue"], "100.00")
        self.assertEqual(stats["gmv"], "118.00")
        entry = {row["date"]: row for row in series}[timezone.localdate()]
        self.assertEqual(entry["revenue"], Decimal("100.00"))
        self.assertEqual(entry["gmv"], Decimal("118.00"))

    def test_get_stats_on_empty_store(self):
        stats = get_stats()
        self.assertEqual(stats["orders_total"], 0)
        self.assertEqual(stats["revenue"], "0")
        self.assertEqual(stats["recent_orders"], [])

    def test_get_stats_average_order_value(self):
        self._seed_orders()
        stats = get_stats()

        self.assertEqual(stats["revenue"], "265.75")
        self.assertEqual(stats["average_order_value"], "88.58")
        self.assertIsInstance(stats["average_order_value"], str)

    def test_get_stats_average_order_value_guards_zero_paid_orders(self):
        from decimal import Decimal

        from orders.models import Order

        for subcase in ("empty store", "only unpaid orders"):
            with self.subTest(subcase=subcase):
                Order.objects.all().delete()
                if subcase == "only unpaid orders":
                    buyer = self.make_user("windowshopper")
                    Order.objects.create(
                        user=buyer,
                        full_name="a",
                        phone="1",
                        address="a",
                        city="c",
                        state="s",
                        pincode="1",
                        status="pending",
                        total_amount=Decimal("99.00"),
                    )
                stats = get_stats()
                self.assertEqual(stats["average_order_value"], "0.00")
                self.assertEqual(stats["orders_pending_fulfilment"], 0)

    def test_get_stats_pending_fulfilment_counts_paid_unshipped_only(self):
        """Fulfilment-pending means payment captured but not dispatched: only 'confirmed' qualifies."""
        from ops.services import PENDING_FULFILMENT_STATUS

        self.assertEqual(PENDING_FULFILMENT_STATUS, "confirmed")
        self._seed_orders()
        stats = get_stats()
        self.assertEqual(stats["orders_pending_fulfilment"], 1)
        self.assertEqual(stats["orders_by_status"]["confirmed"], 1)
        self.assertEqual(stats["orders_by_status"]["pending"], 1)

    def test_low_stock_threshold_is_env_driven(self):
        from products.models import Product

        self.make_product(name="Barely There", stock=2)
        Product.objects.create(
            name="Getting There",
            description="d",
            price=1,
            size=1,
            stock=3,
            category="X",
        )

        with override_settings(LOW_STOCK_THRESHOLD=5):
            default_run = get_health()
        with override_settings(LOW_STOCK_THRESHOLD=2):
            tight_run = get_health()

        self.assertEqual(default_run["low_stock_threshold"], 5)
        self.assertEqual(default_run["low_stock"], 2)
        self.assertEqual(tight_run["low_stock_threshold"], 2)
        self.assertEqual(tight_run["low_stock"], 1)

    def test_threshold_env_value_is_parsed_with_safe_fallback(self):
        import os
        from unittest.mock import patch

        from config.settings import _env_int

        with patch.dict(os.environ, {"LOW_STOCK_THRESHOLD": "7"}):
            self.assertEqual(_env_int("LOW_STOCK_THRESHOLD", 5), 7)
        with patch.dict(os.environ, {"LOW_STOCK_THRESHOLD": "not-a-number"}):
            self.assertEqual(_env_int("LOW_STOCK_THRESHOLD", 5), 5)


@tag("ops")
class SalesSeriesTests(ApiTestCase):
    def _make_order(self, username, status, amount):
        from orders.models import Order

        buyer = self.make_user(username)
        return Order.objects.create(
            user=buyer,
            full_name="a",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            status=status,
            total_amount=Decimal(amount),
        )

    @staticmethod
    def _backdate(order, days_ago):
        # auto_now_add ignores a passed created_at; shift it after the fact.
        from orders.models import Order

        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(days=days_ago)
        )

    def test_series_covers_every_day_ending_today(self):
        series = get_sales_series()
        today = timezone.localdate()

        self.assertEqual(len(series), 30)
        self.assertEqual(series[0]["date"], today - timedelta(days=29))
        self.assertEqual(series[-1]["date"], today)
        dates = [entry["date"] for entry in series]
        self.assertEqual(dates, sorted(dates))
        for entry in series:
            self.assertEqual(entry["revenue"], Decimal("0.00"))
            self.assertEqual(entry["orders"], 0)

    def test_revenue_and_counts_per_day_from_real_paid_orders(self):
        self._make_order("buy1", "confirmed", "100.00")
        self._make_order("buy2", "shipped", "25.00")
        yesterday = self._make_order("buy3", "delivered", "10.50")
        self._make_order("buy4", "pending", "999.00")
        cancelled = self._make_order("buy5", "cancelled", "500.00")
        stale = self._make_order("buy6", "confirmed", "77.00")
        self._backdate(yesterday, 1)
        self._backdate(cancelled, 1)
        self._backdate(stale, 40)

        series = get_sales_series()
        today = timezone.localdate()
        by_date = {entry["date"]: entry for entry in series}
        revenues = [entry["revenue"] for entry in series]

        self.assertIsInstance(by_date[today]["revenue"], Decimal)
        self.assertEqual(str(by_date[today]["revenue"]), "125.00")
        self.assertEqual(by_date[today]["orders"], 2)
        self.assertEqual(
            by_date[today - timedelta(days=1)]["revenue"], Decimal("10.50")
        )
        self.assertEqual(by_date[today - timedelta(days=1)]["orders"], 1)
        self.assertNotIn(Decimal("999.00"), revenues)
        self.assertNotIn(Decimal("500.00"), revenues)
        self.assertNotIn(Decimal("77.00"), revenues)
        self.assertEqual(sum(entry["orders"] for entry in series), 3)

    def test_window_boundary_respected(self):
        edge = self._make_order("edgebuyer", "confirmed", "50.00")
        outside = self._make_order("stalebuyer", "confirmed", "60.00")
        self._backdate(edge, 2)
        self._backdate(outside, 3)

        series = get_sales_series(days=3)
        today = timezone.localdate()

        self.assertEqual(len(series), 3)
        self.assertEqual(series[0]["date"], today - timedelta(days=2))
        self.assertEqual(series[-1]["date"], today)
        self.assertEqual(series[0]["revenue"], Decimal("50.00"))
        self.assertEqual(sum(entry["orders"] for entry in series), 1)

    def test_zero_fill_for_empty_days_between_busy_days(self):
        first = self._make_order("b1", "confirmed", "20.00")
        second = self._make_order("b2", "confirmed", "30.00")
        self._backdate(first, 5)
        self._backdate(second, 3)

        by_date = {entry["date"]: entry for entry in get_sales_series()}
        gap = by_date[timezone.localdate() - timedelta(days=4)]

        self.assertEqual(gap["revenue"], Decimal("0.00"))
        self.assertEqual(gap["orders"], 0)
        self.assertEqual(
            by_date[timezone.localdate() - timedelta(days=5)]["revenue"],
            Decimal("20.00"),
        )
        self.assertEqual(
            by_date[timezone.localdate() - timedelta(days=3)]["revenue"],
            Decimal("30.00"),
        )

    def test_window_is_env_tunable_with_explicit_override(self):
        self.assertEqual(settings.DASHBOARD_SALES_WINDOW_DAYS, 30)
        with override_settings(DASHBOARD_SALES_WINDOW_DAYS=7):
            self.assertEqual(len(get_sales_series()), 7)
        self.assertEqual(len(get_sales_series(days=3)), 3)

    def test_nonsense_window_falls_back_to_a_single_day(self):
        for bad in (0, -5):
            with self.subTest(bad=bad):
                with override_settings(DASHBOARD_SALES_WINDOW_DAYS=bad):
                    self.assertEqual(len(get_sales_series()), 1)


@tag("ops")
class DashboardAccessTests(ApiTestCase):
    def test_dashboard_requires_staff(self):
        res = self.client.get("/admin/dashboard/")
        self.assertEqual(res.status_code, 302)
        self.assertIn("login", res.headers["Location"])

    def test_dashboard_renders_for_staff(self):
        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.client.login(username="boss", password="boss-pass-123")
        res = self.client.get("/admin/dashboard/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Store dashboard")

    def test_dashboard_lists_recent_orders_with_usernames(self):
        from decimal import Decimal

        from orders.models import Order

        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.client.login(username="boss", password="boss-pass-123")
        buyer = self.make_user("dashbuyer")
        Order.objects.create(
            user=buyer,
            full_name="a",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            status="confirmed",
            total_amount=Decimal("42.00"),
        )
        res = self.client.get("/admin/dashboard/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "dashbuyer")

    def test_dashboard_renders_new_kpi_cards(self):
        from decimal import Decimal

        from orders.models import Order

        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.client.login(username="boss", password="boss-pass-123")
        buyer = self.make_user("kpibuyer")
        kpis = (("confirmed", "100.00"), ("shipped", "25.00"), ("pending", "50.00"))
        for status, amount in kpis:
            Order.objects.create(
                user=buyer,
                full_name="a",
                phone="1",
                address="a",
                city="c",
                state="s",
                pincode="1",
                status=status,
                total_amount=Decimal(amount),
            )

        res = self.client.get("/admin/dashboard/")

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "all statuses")
        self.assertEqual(res.context["stats"]["orders_total"], 3)
        self.assertContains(res, "Average order value")
        self.assertContains(res, "paid revenue ÷ paid orders")
        self.assertContains(res, "₹62.50")
        self.assertContains(res, "Pending fulfilment")
        self.assertContains(res, "paid, awaiting shipment (confirmed)")
        self.assertContains(res, "Orders · pending")
        self.assertContains(res, "awaiting payment")

    def test_dashboard_survives_orders_with_deleted_users(self):
        from decimal import Decimal
        from unittest.mock import patch

        from orders.models import Order

        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.client.login(username="boss", password="boss-pass-123")
        buyer = self.make_user("goner")
        Order.objects.create(
            user=buyer,
            full_name="a",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            status="pending",
            total_amount=Decimal("42.00"),
        )
        # make ONLY the buyer's lookup fail (session auth also uses .get)
        real_get = User.objects.get

        def selective_get(*args, **kwargs):
            pk = kwargs.get("pk", args[0] if args else None)
            if pk == buyer.id:
                raise User.DoesNotExist
            return real_get(*args, **kwargs)

        with patch.object(User.objects, "get", side_effect=selective_get):
            res = self.client.get("/admin/dashboard/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "42.00")

    def test_dashboard_shows_low_and_out_of_stock(self):
        from products.models import Product

        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.client.login(username="boss", password="boss-pass-123")
        low = self.make_product(name="Low Stock One", stock=2)
        Product.objects.create(
            name="Empty Bottle", description="d", price=1, size=1, stock=0, category="X"
        )
        healthy = self.make_product(name="Healthy Stock", stock=50)

        res = self.client.get("/admin/dashboard/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, low.name)
        self.assertNotContains(res, healthy.name)

    def test_dashboard_low_stock_classification_follows_threshold(self):
        from products.models import Product

        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.client.login(username="boss", password="boss-pass-123")
        self.make_product(name="Threshold Edge Two", stock=2)
        Product.objects.create(
            name="Threshold Edge Three",
            description="d",
            price=1,
            size=1,
            stock=3,
            category="X",
        )

        with override_settings(LOW_STOCK_THRESHOLD=5):
            res = self.client.get("/admin/dashboard/")
            self.assertEqual(res.status_code, 200)
            self.assertContains(res, "Threshold Edge Two")
            self.assertContains(res, "Threshold Edge Three")

        with override_settings(LOW_STOCK_THRESHOLD=2):
            res = self.client.get("/admin/dashboard/")
            self.assertEqual(res.status_code, 200)
            self.assertContains(res, "Threshold Edge Two")
            self.assertNotContains(res, "Threshold Edge Three")
            self.assertContains(res, "(≤ 2)")

    def test_dashboard_recent_orders_context_shape_unchanged(self):
        from decimal import Decimal

        from orders.models import Order

        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.client.login(username="boss", password="boss-pass-123")
        buyer = self.make_user("ctxbuyer")
        Order.objects.create(
            user=buyer,
            full_name="a",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            status="confirmed",
            total_amount=Decimal("42.00"),
        )

        res = self.client.get("/admin/dashboard/")

        row = res.context["recent_orders"][0]
        self.assertEqual(
            set(row),
            {"id", "status", "total_amount", "created_at", "user_id", "username"},
        )
        self.assertEqual(row["username"], "ctxbuyer")
        self.assertEqual(row["user_id"], buyer.id)

    def test_dashboard_resolves_order_users_in_one_query(self):
        from decimal import Decimal

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from orders.models import Order

        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.client.login(username="boss", password="boss-pass-123")
        for i in range(3):
            buyer = self.make_user(f"batch{i}")
            Order.objects.create(
                user=buyer,
                full_name="a",
                phone="1",
                address="a",
                city="c",
                state="s",
                pincode="1",
                status="confirmed",
                total_amount=Decimal("10.00"),
            )

        with CaptureQueriesContext(connection) as ctx:
            self.client.get("/admin/dashboard/")

        in_queries = [
            q["sql"]
            for q in ctx.captured_queries
            if "auth_user" in q["sql"] and " IN " in q["sql"]
        ]
        self.assertEqual(len(in_queries), 1, in_queries)

    def test_dashboard_survives_user_vanishing_mid_render(self):
        from decimal import Decimal
        from unittest.mock import patch

        from orders.models import Order

        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.client.login(username="boss", password="boss-pass-123")
        buyer = self.make_user("vanisher")
        Order.objects.create(
            user=buyer,
            full_name="a",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            status="pending",
            total_amount=Decimal("42.00"),
        )

        with patch.object(User.objects, "in_bulk", return_value={}):
            res = self.client.get("/admin/dashboard/")

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.context["recent_orders"][0]["username"], "—")


@tag("ops")
class DashboardSalesChartTests(ApiTestCase):
    def setUp(self):
        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.assertTrue(self.client.login(username="boss", password="boss-pass-123"))

    def _order(self, username, status, amount, days_ago=0):
        from orders.models import Order

        buyer = self.make_user(username)
        order = Order.objects.create(
            user=buyer,
            full_name="a",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            status=status,
            total_amount=Decimal(amount),
        )
        if days_ago:
            Order.objects.filter(pk=order.pk).update(
                created_at=timezone.now() - timedelta(days=days_ago)
            )
        return order

    def test_dashboard_renders_sales_over_time_chart_from_real_data(self):
        self._order("chartbuyer", "confirmed", "42.00")
        self._order("olderbuyer", "shipped", "30.00", days_ago=2)
        self._order("windowshopper", "pending", "999.00")

        res = self.client.get("/admin/dashboard/")

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Sales over time")
        self.assertContains(res, "Last 30 days")
        self.assertContains(res, 'role="img"')
        self.assertContains(res, "42.00")
        self.assertContains(res, "30.00")

        series = res.context["sales_series"]
        by_date = {entry["date"]: entry for entry in series}
        self.assertEqual(len(series), 30)
        self.assertEqual(by_date[timezone.localdate()]["revenue"], Decimal("42.00"))
        self.assertEqual(by_date[timezone.localdate()]["orders"], 1)
        self.assertEqual(
            by_date[timezone.localdate() - timedelta(days=2)]["revenue"],
            Decimal("30.00"),
        )
        self.assertEqual(res.context["sales_max_revenue"], Decimal("42.00"))

    def test_dashboard_chart_aria_summary_matches_series(self):
        self._order("chartbuyer", "confirmed", "42.00")
        self._order("olderbuyer", "shipped", "30.00", days_ago=2)
        self._order("windowshopper", "pending", "999.00")

        res = self.client.get("/admin/dashboard/")

        expected = (
            "Sales over time for the last 30 days: 2 paid orders, total revenue ₹72.00"
        )
        self.assertContains(res, f'aria-label="{expected}"')

    def test_dashboard_sales_window_setting_reaches_the_chart(self):
        self._order("chartbuyer", "confirmed", "42.00")

        with override_settings(DASHBOARD_SALES_WINDOW_DAYS=7):
            res = self.client.get("/admin/dashboard/")

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Last 7 days")
        self.assertEqual(len(res.context["sales_series"]), 7)


@tag("ops")
class SiteSettingsAdminTests(ApiTestCase):
    def setUp(self):
        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.assertTrue(self.client.login(username="boss", password="boss-pass-123"))

    def test_changelist_redirects_to_change_form(self):
        from ops.models import SiteSettings

        SiteSettings.load()
        res = self.client.get("/admin/ops/sitesettings/")
        self.assertEqual(res.status_code, 302)
        self.assertIn("/admin/ops/sitesettings/1/change/", res.headers["Location"])

    def test_changelist_creates_nothing_when_row_missing(self):
        res = self.client.get("/admin/ops/sitesettings/")
        self.assertEqual(res.status_code, 200)

    def test_change_form_renders_and_saves(self):
        from ops.models import SiteSettings

        SiteSettings.load()
        res = self.client.get("/admin/ops/sitesettings/1/change/")
        self.assertEqual(res.status_code, 200)
        res = self.client.post(
            "/admin/ops/sitesettings/1/change/",
            {
                "support_email": "ops@maison.example",
                "support_phone": "+91 90000 00000",
                "whatsapp_number": "919000000000",
                "whatsapp_message": "Hello from tests",
                "instagram_url": "https://instagram.com/maison.example",
                "locale": "en-us",
                "_save": "Save",
            },
            follow=True,
        )
        self.assertEqual(res.status_code, 200)
        row = SiteSettings.load()
        self.assertEqual(row.support_email, "ops@maison.example")

    def test_change_form_exposes_identity_and_maintenance(self):
        from ops.models import SiteSettings

        SiteSettings.load()
        res = self.client.get("/admin/ops/sitesettings/1/change/")

        self.assertEqual(res.status_code, 200)
        for field in ("name", "logo", "locale", "maintenance_mode"):
            self.assertContains(res, f'name="{field}"')
        self.assertContains(res, "Store identity")
        self.assertContains(res, "Store availability")

    def test_admin_save_round_trips_identity_and_maintenance(self):
        from ops.models import SiteSettings

        SiteSettings.load()
        res = self.client.post(
            "/admin/ops/sitesettings/1/change/",
            {
                "support_email": "",
                "support_phone": "",
                "whatsapp_number": "",
                "whatsapp_message": "",
                "instagram_url": "",
                "name": "Atelier Test",
                "locale": "fr",
                "maintenance_mode": "on",
                "_save": "Save",
            },
            follow=True,
        )

        self.assertEqual(res.status_code, 200)
        row = SiteSettings.load()
        self.assertEqual(row.name, "Atelier Test")
        self.assertEqual(row.locale, "fr")
        self.assertTrue(row.maintenance_mode)
        data = self.client.get("/api/v1/store/config/").json()
        self.assertEqual(data["name"], "Atelier Test")
        self.assertEqual(data["locale"], "fr")
        self.assertIs(data["maintenance_mode"], True)

        self.client.post(
            "/admin/ops/sitesettings/1/change/",
            {
                "support_email": "",
                "support_phone": "",
                "whatsapp_number": "",
                "whatsapp_message": "",
                "instagram_url": "",
                "name": "",
                "locale": "fr",
                "_save": "Save",
            },
            follow=True,
        )
        row = SiteSettings.load()
        self.assertEqual(row.name, "")
        self.assertFalse(row.maintenance_mode)
        self.assertEqual(self.client.get("/api/v1/store/config/").json()["name"], "")

    def test_api_settings_serves_admin_edited_values(self):
        from ops.models import SiteSettings

        SiteSettings.load()
        self.client.post(
            "/admin/ops/sitesettings/1/change/",
            {
                "support_email": "care@maison.example",
                "support_phone": "",
                "whatsapp_number": "",
                "whatsapp_message": "",
                "instagram_url": "",
                "locale": "en-us",
                "_save": "Save",
            },
            follow=True,
        )
        data = self.client.get("/api/v1/store/config/").json()
        self.assertEqual(data["support_email"], "care@maison.example")


@tag("ops")
class DashboardTemplateTagTests(ApiTestCase):
    def test_ops_dashboard_cards_tag_renders(self):
        from ops.templatetags.ops_dashboard import (
            register as _register,  # noqa: F401  (loads the tag library)
        )

        request = RequestFactory().get("/")
        html = Template("{% load ops_dashboard %}{% ops_dashboard_cards %}").render(
            RequestContext(request)
        )
        self.assertIn("ok", html)


@tag("ops")
class DashboardCapabilityGateTests(ApiTestCase):
    def _dashboard_get(self, path="/admin/dashboard/"):
        return self.client.get(path)

    def test_anonymous_is_redirected_to_admin_login(self):
        res = self._dashboard_get()
        self.assertEqual(res.status_code, 302)
        self.assertTrue(res.url.startswith("/admin/login/"))

    def test_reports_read_roles_render_the_dashboard(self):
        for role in (ROLE_FINANCE, ROLE_MARKETING, ROLE_ADMIN):
            with self.subTest(role=role):
                viewer = self._role_user(role, f"reports-{role}")
                self.client.force_login(viewer)
                res = self._dashboard_get()
                self.assertEqual(res.status_code, 200)
                self.assertContains(res, "Store dashboard")

    def test_non_grantee_staff_roles_get_403(self):
        for role in (ROLE_SUPPORT, ROLE_CATALOGUE, ROLE_INVENTORY):
            with self.subTest(role=role):
                viewer = self._role_user(role, f"blocked-{role}")
                self.client.force_login(viewer)
                res = self._dashboard_get()
                self.assertEqual(res.status_code, 403)

    def test_roleless_staff_gets_403(self):
        viewer = User.objects.create_user(
            username="roleless-dash",
            email="roleless-dash@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )
        self.client.force_login(viewer)
        res = self._dashboard_get()
        self.assertEqual(res.status_code, 403)

    def test_superuser_bypass_renders_the_dashboard(self):
        User.objects.create_superuser(
            "dash-root", "dash-root@example.com", TEST_PASSWORD
        )
        self.client.force_login(User.objects.get(username="dash-root"))
        res = self._dashboard_get()
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Store dashboard")

    def test_gate_covers_both_mount_families(self):
        viewer = self._role_user(ROLE_SUPPORT, "dual-mount-support")
        self.client.force_login(viewer)
        res = self._dashboard_get("/api/v1/admin/dashboard/")
        self.assertEqual(res.status_code, 403)

    def _role_user(self, role, username):
        from django.contrib.auth.models import Group

        user = User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password=TEST_PASSWORD,
            is_staff=True,
        )
        user.groups.add(Group.objects.get_or_create(name=role)[0])
        return user


@tag("ops")
class DeploymentAlertingCheckTests(TestCase):
    """AUD-006 residual: a production-shaped boot with a silent alert channel must fail manage.py check, while local/ci/test boots stay green.

    ``run_checks`` is used instead of importing ``ops.checks`` so this class also
    runs against the base tree, where the check is not registered yet.
    """

    PRODUCTION = {
        "DJANGO_ENV": "production",
        "DEBUG": False,
        "SECURE_SSL_REDIRECT": True,
        "SECURE_HSTS_SECONDS": 31536000,
        "REST_FRAMEWORK": {**settings.REST_FRAMEWORK, "NUM_PROXIES": 2},
    }
    FAKE_DSN = "https://not-a-real-key@o0.ingest.us.example.invalid/0"
    FAKE_RECIPIENT = "ops@example.test"

    def ops_messages(self):
        return [
            message
            for message in run_checks(app_configs=[apps.get_app_config("ops")])
            if (message.id or "").startswith("ops.")
        ]

    def ids(self):
        return {message.id for message in self.ops_messages()}

    def with_environment(self, **overrides):
        return override_settings(
            **{**self.PRODUCTION, **overrides},
            SENTRY_DSN="",
            ALERT_RECIPIENTS="",
        )

    def test_production_without_a_channel_emits_both_errors_and_echoes_no_values(
        self,
    ):
        with self.with_environment():
            messages = {message.id: message for message in self.ops_messages()}
        self.assertEqual(set(messages), {"ops.E001", "ops.E002"})
        self.assertIn("SENTRY_DSN", messages["ops.E001"].msg)
        self.assertIn("deploy-runbook.md", messages["ops.E001"].msg)
        self.assertIn("ALERT_RECIPIENTS", messages["ops.E002"].msg)
        self.assertIn("deploy-runbook.md", messages["ops.E002"].msg)

        # The error for the missing channel must not echo the other channel's
        # configured value either.
        with override_settings(
            **self.PRODUCTION, SENTRY_DSN=self.FAKE_DSN, ALERT_RECIPIENTS=""
        ):
            recipients_error = {message.id: message for message in self.ops_messages()}[
                "ops.E002"
            ]
        self.assertNotIn(self.FAKE_DSN, recipients_error.msg + recipients_error.hint)
        with override_settings(
            **self.PRODUCTION, SENTRY_DSN="", ALERT_RECIPIENTS=self.FAKE_RECIPIENT
        ):
            dsn_error = {message.id: message for message in self.ops_messages()}[
                "ops.E001"
            ]
        self.assertNotIn(self.FAKE_RECIPIENT, dsn_error.msg + dsn_error.hint)

    def test_production_with_both_channels_configured_emits_nothing(self):
        # Control: the check is live, so the empty result below is the guard's
        # silence, not a tree where the guard was never registered.
        with self.with_environment():
            self.assertIn("ops.E001", self.ids())
        with override_settings(
            **self.PRODUCTION,
            SENTRY_DSN=self.FAKE_DSN,
            ALERT_RECIPIENTS=f" {self.FAKE_RECIPIENT} ,",
        ):
            self.assertEqual(self.ops_messages(), [])

    def test_dev_and_test_environments_do_not_emit_the_production_errors(self):
        # Control: the same missing configuration is loud when production-shaped.
        with self.with_environment():
            self.assertTrue(self.ops_messages())
        for environment in ("local", "ci"):
            with (
                self.subTest(environment=environment),
                self.with_environment(DJANGO_ENV=environment),
            ):
                self.assertEqual(self.ops_messages(), [])
        with self.with_environment(DEBUG=True):
            self.assertEqual(self.ops_messages(), [])

    def test_the_guard_uses_the_senders_recipient_parser(self):
        with override_settings(
            **self.PRODUCTION, SENTRY_DSN=self.FAKE_DSN, ALERT_RECIPIENTS=" , ,"
        ):
            self.assertEqual(alerts._recipients(), [])
            self.assertIn("ops.E002", self.ids())
        with override_settings(
            **self.PRODUCTION,
            SENTRY_DSN=self.FAKE_DSN,
            ALERT_RECIPIENTS=f" {self.FAKE_RECIPIENT} ,",
        ):
            self.assertEqual(alerts._recipients(), [self.FAKE_RECIPIENT])
            self.assertNotIn("ops.E002", self.ids())

    def test_manage_py_check_exits_non_zero_for_an_unconfigured_production_boot(
        self,
    ):
        with self.with_environment():
            try:
                call_command("check", stdout=io.StringIO(), stderr=io.StringIO())
            except SystemCheckError as exc:
                message = str(exc)
            else:
                self.fail(
                    "manage.py check must fail for an unconfigured production boot"
                )
        self.assertIn("ops.E001", message)
        self.assertIn("ops.E002", message)
