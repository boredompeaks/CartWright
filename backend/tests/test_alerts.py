from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache, caches
from django.core.management import call_command
from django.test import override_settings, tag
from django.utils import timezone

from common import notifications
from common.models import AuditEvent, NotificationIntent, NotificationOutbox
from common.testing import ApiTestCase, extract_link_params
from ops import alerts
from ops import services as ops_services
from ops import views as ops_views
from ops.services import check_stock_alerts


def alert_recipients(value):
    return override_settings(ALERT_RECIPIENTS=value)


def isolated_alert_cache(**overrides):
    """Alert tests that inspect cooldown marks use their own in-process cache.

    The deployment alert cache is file-based at a shared location, so two test
    suites running side by side would otherwise clear each other's markers.
    """
    return override_settings(
        CACHES={
            **settings.CACHES,
            "alerts": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "alerts-test-isolated",
            },
        },
        **overrides,
    )


def _clear_cooldowns():
    caches["alerts"].clear()


def _seed_failures(count, minutes_ago=1):
    now = timezone.now()
    for i in range(count):
        marker = f"seed-{now.timestamp()}-{i}"
        # The trail is append-only, so backdate at insert time through the
        # auto_now_add clock rather than rewriting the row afterwards.
        with mock.patch.object(
            timezone,
            "now",
            return_value=now - timedelta(minutes=minutes_ago),
        ):
            AuditEvent.record("payment.signature_rejected", detail={"seeded": marker})


@tag("alerts")
class AlertRecipientTests(ApiTestCase):
    def test_recipients_parse_split_strip_dedupe(self):
        with alert_recipients("a@x.com, b@x.com ,a@x.com,"):
            self.assertEqual(alerts._recipients(), ["a@x.com", "b@x.com"])

    def test_no_recipients_disables_every_alert(self):
        with alert_recipients(""):
            _clear_cooldowns()
            sent = alerts.notify_low_stock(
                [{"id": 1, "name": "Rose Aurum", "stock": 2}]
            )
        self.assertFalse(sent)
        self.assertEqual(len(mail.outbox), 0)


@tag("alerts")
class LowStockAlertTests(ApiTestCase):
    def test_low_stock_breach_sends_one_mail_per_recipient(self):
        with alert_recipients("staff@x.com, boss@x.com"):
            _clear_cooldowns()
            sent = alerts.notify_low_stock(
                [{"id": 1, "name": "Rose Aurum", "stock": 2}]
            )
        self.assertTrue(sent)
        self.assertEqual([m.to for m in mail.outbox], [["staff@x.com"], ["boss@x.com"]])
        message = mail.outbox[0]
        self.assertEqual(message.subject, "Low stock alert")
        self.assertIn("Rose Aurum (id 1): 2 in stock", message.body)
        self.assertEqual(message.from_email, settings.DEFAULT_FROM_EMAIL)

    def test_no_breach_no_alert(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            self.assertFalse(alerts.notify_low_stock([]))
        self.assertEqual(len(mail.outbox), 0)

    def test_out_of_stock_breach_sends(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            sent = alerts.notify_out_of_stock(
                [{"id": 3, "name": "Oud Royale", "stock": 0}]
            )
        self.assertTrue(sent)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Out of stock alert")
        self.assertIn("Oud Royale (id 3): 0 in stock", mail.outbox[0].body)

    def test_check_stock_alerts_fires_both_breaches(self):
        self.make_product(name="Low One", stock=2)
        self.make_product(name="Gone One", stock=0)
        self.make_product(name="Fine One", stock=99)
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            check_stock_alerts()
        subjects = sorted(m.subject for m in mail.outbox)
        self.assertEqual(subjects, ["Low stock alert", "Out of stock alert"])
        self.assertIn("Low One (id", mail.outbox[0].body)

    def test_check_stock_alerts_silent_when_no_breach(self):
        self.make_product(name="Fine One", stock=99)
        with alert_recipients("staff@x.com"):
            check_stock_alerts()
        self.assertEqual(len(mail.outbox), 0)


@tag("alerts")
class CooldownTests(ApiTestCase):
    def test_second_alert_inside_window_is_suppressed(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            first = alerts.notify_low_stock(
                [{"id": 1, "name": "Rose Aurum", "stock": 2}]
            )
            second = alerts.notify_low_stock(
                [{"id": 1, "name": "Rose Aurum", "stock": 2}]
            )
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(len(mail.outbox), 1)

    def test_cooldown_is_per_alert_type(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            alerts.notify_low_stock([{"id": 1, "name": "Rose Aurum", "stock": 2}])
            sent = alerts.notify_out_of_stock(
                [{"id": 2, "name": "Gone One", "stock": 0}]
            )
        self.assertTrue(sent)
        self.assertEqual(len(mail.outbox), 2)

    def test_cooldown_expires_after_window(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            self.assertTrue(
                alerts.notify_low_stock([{"id": 1, "name": "Rose Aurum", "stock": 2}])
            )
            # Simulate the window passing by expiring the marker directly
            # (deterministic — no sleeps, no time mocking).
            caches["alerts"].delete("alerts:cooldown:low_stock")
            self.assertTrue(
                alerts.notify_low_stock([{"id": 1, "name": "Rose Aurum", "stock": 2}])
            )
        self.assertEqual(len(mail.outbox), 2)

    def test_suppressed_alert_is_logged_not_silent(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            alerts.notify_low_stock([{"id": 1, "name": "Rose Aurum", "stock": 2}])
            with self.assertLogs("ops.alerts", level="INFO") as logs:
                alerts.notify_low_stock([{"id": 1, "name": "Rose Aurum", "stock": 2}])
        self.assertIn("suppressed", "\n".join(logs.output))


@tag("alerts")
class PaymentFailureSpikeTests(ApiTestCase):
    def test_below_threshold_no_alert(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            _seed_failures(2)
            self.assertFalse(alerts.check_payment_failure_spike())
        self.assertEqual(len(mail.outbox), 0)

    def test_at_threshold_fires_spike_alert(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            _seed_failures(3)
            self.assertTrue(alerts.check_payment_failure_spike())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Payment failure spike alert")
        body = mail.outbox[0].body
        self.assertIn("3 payment attempts failed", body)
        self.assertIn("payment.signature_rejected", body)

    def test_failures_outside_window_do_not_count(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            _seed_failures(2, minutes_ago=10)
            _seed_failures(1, minutes_ago=1)
            self.assertFalse(alerts.check_payment_failure_spike())
        self.assertEqual(len(mail.outbox), 0)

    def test_spike_alert_is_cooldown_deduped(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            _seed_failures(3)
            self.assertTrue(alerts.check_payment_failure_spike())
            _seed_failures(3)
            self.assertFalse(alerts.check_payment_failure_spike())
        self.assertEqual(len(mail.outbox), 1)

    def test_no_recipients_skips_the_spike_query_entirely(self):
        _clear_cooldowns()
        with mock.patch.object(AuditEvent.objects, "filter") as filter_mock:
            self.assertFalse(alerts.check_payment_failure_spike())
        filter_mock.assert_not_called()
        self.assertEqual(len(mail.outbox), 0)


@tag("alerts")
class SpikeDashboardWiringTests(ApiTestCase):
    def setUp(self):
        User.objects.create_superuser("boss", "boss@example.com", "boss-pass-123")
        self.assertTrue(self.client.login(username="boss", password="boss-pass-123"))

    def test_dashboard_load_fires_spike_alert_from_audit_trail(self):
        _seed_failures(3)
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            res = self.client.get("/admin/dashboard/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Payment failure spike alert")
        self.assertIn("payment.signature_rejected", mail.outbox[0].body)

    def test_dashboard_spike_alert_is_cooldown_deduped(self):
        _seed_failures(3)
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            self.client.get("/admin/dashboard/")
            self.client.get("/admin/dashboard/")
        self.assertEqual(len(mail.outbox), 1)

    def test_dashboard_with_no_recipients_skips_the_spike_query(self):
        _clear_cooldowns()
        with mock.patch.object(AuditEvent.objects, "filter") as filter_mock:
            res = self.client.get("/admin/dashboard/")
        self.assertEqual(res.status_code, 200)
        filter_mock.assert_not_called()
        self.assertEqual(len(mail.outbox), 0)


@tag("alerts")
class SecurityChangeAlertTests(ApiTestCase):
    def _reset_password(self, username):
        res = self.client.post(
            "/api/v1/account/password-reset/",
            {"email": f"{username}@example.com"},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        uid, token = extract_link_params(mail.outbox[-1].body, "reset-password")
        return self.client.post(
            "/api/v1/account/password-reset/confirm/",
            {"uid": uid, "token": token, "password": "N3w-Passphrase!"},
            format="json",
        )

    def test_password_reset_end_to_end_sends_security_alert(self):
        self.register_and_verify(username="resetalert")
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            res = self._reset_password("resetalert")
            self.assertEqual(res.status_code, 200, res.data)
        staff_alerts = [
            m for m in mail.outbox if m.subject == "Security-sensitive account change"
        ]
        self.assertEqual(len(staff_alerts), 1)
        self.assertEqual(staff_alerts[0].to, ["staff@x.com"])
        self.assertIn("resetalert", staff_alerts[0].body)
        self.assertIn("Password reset completed", staff_alerts[0].body)

    def test_no_recipients_password_reset_still_succeeds(self):
        self.register_and_verify(username="resetalert2")
        res = self._reset_password("resetalert2")
        self.assertEqual(res.status_code, 200, res.data)


@tag("alerts")
class HealthProbeAlertTests(ApiTestCase):
    def test_degraded_health_sends_no_alert_mail(self):
        # S3/H3: the probe is polled by every release waiter, so it must not
        # send SMTP (or even stamp the alert cooldown) on a degraded answer.
        degraded = {
            "status": "degraded",
            "checks": {"database": False},
            "pending_orders": None,
            "carts": None,
            "low_stock": 0,
            "out_of_stock": 0,
            "low_stock_threshold": 5,
            "stock_alert_checked": False,
        }
        with isolated_alert_cache(ALERT_RECIPIENTS="staff@x.com"):
            _clear_cooldowns()
            with mock.patch.object(
                ops_views.public_health, "get", return_value=degraded
            ):
                with mock.patch.object(notifications, "send_email") as send:
                    res = self.client.get("/health/")
            self.assertIsNone(
                caches["alerts"].get("alerts:cooldown:integration_outage")
            )
        self.assertEqual(res.status_code, 503)
        send.assert_not_called()

    def test_healthy_health_sends_nothing(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            res = self.client.get("/health/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)


@tag("alerts")
class IntegrationHealthAlertTests(ApiTestCase):
    def setUp(self):
        mail.outbox.clear()

    def tearDown(self):
        mail.outbox.clear()

    @staticmethod
    def _degraded():
        return {
            "status": "degraded",
            "checks": {"database": False, "media_writable": True},
            "pending_orders": None,
            "carts": None,
            "low_stock": 0,
            "out_of_stock": 0,
            "low_stock_threshold": 5,
            "stock_alert_checked": False,
        }

    def test_degraded_health_alerts_from_the_worker_tick(self):
        with isolated_alert_cache(ALERT_RECIPIENTS="staff@x.com"):
            _clear_cooldowns()
            with mock.patch.object(
                ops_services, "get_health", return_value=self._degraded()
            ):
                self.assertTrue(ops_services.check_integration_health())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Integration outage alert")
        self.assertIn("degraded", mail.outbox[0].body)

    def test_healthy_health_is_silent_on_the_worker_tick(self):
        healthy = {
            "status": "ok",
            "checks": {"database": True},
            "pending_orders": 0,
            "carts": 0,
            "low_stock": 0,
            "out_of_stock": 0,
            "low_stock_threshold": 5,
            "stock_alert_checked": False,
        }
        with isolated_alert_cache(ALERT_RECIPIENTS="staff@x.com"):
            _clear_cooldowns()
            with mock.patch.object(ops_services, "get_health", return_value=healthy):
                self.assertFalse(ops_services.check_integration_health())
        self.assertEqual(len(mail.outbox), 0)

    def test_stale_heartbeat_with_an_empty_outbox_still_alerts(self):
        # Devin #345-1: a dead pipeline with nothing queued must still page.
        from common.models import NotificationDrainHeartbeat

        NotificationDrainHeartbeat.objects.all().delete()
        with isolated_alert_cache(ALERT_RECIPIENTS="staff@x.com"):
            _clear_cooldowns()
            with override_settings(NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS=0):
                self.assertTrue(ops_services.check_integration_health())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Integration outage alert")
        self.assertIn("notification_outbox_healthy=False", mail.outbox[0].body)


@tag("alerts")
class NotificationBacklogAlertTests(ApiTestCase):
    def setUp(self):
        mail.outbox.clear()
        caches["alerts"].clear()
        self.now = timezone.now()
        self._override = isolated_alert_cache(
            ALERT_RECIPIENTS="staff@x.com",
            CELERY_BEAT_DRAIN_OUTBOX_SECONDS=60,
            NOTIFICATION_DRAIN_INTERVAL_SECONDS=None,
        )
        self._override.enable()

    def tearDown(self):
        # Clear the isolated cache while the override still selects it.
        caches["alerts"].clear()
        self._override.disable()
        mail.outbox.clear()

    def _outbox(
        self,
        *,
        status=NotificationOutbox.Status.PENDING,
        due_seconds_ago=0,
        expires_in=3600,
        tag="row",
        payload=None,
    ):
        return NotificationOutbox.objects.create(
            event_type="order.paid",
            dedup_key=f"backlog-{tag}-{timezone.now().isoformat()}",
            payload=payload or {},
            status=status,
            next_attempt_at=self.now - timedelta(seconds=due_seconds_ago),
            expires_at=self.now + timedelta(seconds=expires_in),
        )

    def _intent(
        self,
        *,
        age_seconds=0,
        claimed_until=None,
        status=NotificationIntent.Status.PENDING,
        tag="intent",
    ):
        intent = NotificationIntent.objects.create(
            event_type="order.paid",
            dedup_key=f"backlog-intent-{tag}-{timezone.now().isoformat()}",
            status=status,
            claimed_until=claimed_until,
        )
        # created_at is auto_now_add, so age is set by an explicit update.
        NotificationIntent.objects.filter(pk=intent.pk).update(
            created_at=self.now - timedelta(seconds=age_seconds)
        )
        return intent

    def test_fresh_rows_are_silent(self):
        self._outbox(tag="fresh", expires_in=3600)
        self._intent(tag="fresh")
        self.assertFalse(alerts.check_notification_backlog(now=self.now))
        self.assertEqual(len(mail.outbox), 0)

    def test_backlog_window_matches_the_health_window(self):
        # The local cadence copy exists only for the import-graph ratchet; it
        # must never drift from the S2 definition the health gate uses.
        from ops.services import _drain_interval_seconds

        for interval in (None, 120):
            with self.subTest(interval=interval):
                with override_settings(
                    CELERY_BEAT_DRAIN_OUTBOX_SECONDS=60,
                    NOTIFICATION_DRAIN_INTERVAL_SECONDS=interval,
                ):
                    self.assertEqual(
                        alerts._notification_stale_seconds(),
                        5 * _drain_interval_seconds(),
                    )

    def test_aged_claimable_row_fires_once_per_cooldown(self):
        # Hand literal at the 60s beat default: five ticks = 300s.
        row = self._outbox(due_seconds_ago=301, tag="stale")
        self.assertTrue(alerts.check_notification_backlog(now=self.now))
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.subject, "Notification backlog alert")
        self.assertIn("Stale claimable outbox rows: 1", message.body)
        self.assertIn(f"outbox pk={row.pk}", message.body)
        self.assertIn("300 seconds", message.body)
        # The cooldown key is this alert's own, and a second tick inside the
        # window sends nothing.
        self.assertIsNotNone(
            caches["alerts"].get("alerts:cooldown:notification_backlog")
        )
        self.assertFalse(alerts.check_notification_backlog(now=self.now))
        self.assertEqual(len(mail.outbox), 1)

    def test_claimable_row_exactly_at_the_window_is_silent(self):
        self._outbox(due_seconds_ago=300, tag="boundary")
        self.assertFalse(alerts.check_notification_backlog(now=self.now))
        self.assertEqual(len(mail.outbox), 0)

    def test_aged_unleased_intent_fires(self):
        intent = self._intent(age_seconds=301, tag="aged")
        self.assertTrue(alerts.check_notification_backlog(now=self.now))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Stale unleased pending intents: 1", mail.outbox[0].body)
        self.assertIn(f"intent pk={intent.pk}", mail.outbox[0].body)

    def test_aged_intent_with_a_live_lease_is_not_stale(self):
        self._intent(
            age_seconds=301,
            claimed_until=self.now + timedelta(seconds=60),
            tag="leased",
        )
        self.assertFalse(alerts.check_notification_backlog(now=self.now))
        self.assertEqual(len(mail.outbox), 0)

    def test_expired_undelivered_row_fires(self):
        row = self._outbox(expires_in=-1, tag="expired")
        self.assertTrue(alerts.check_notification_backlog(now=self.now))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Expired undelivered outbox rows: 1", mail.outbox[0].body)
        self.assertIn(f"outbox pk={row.pk}", mail.outbox[0].body)

    def test_lines_are_bounded_and_never_carry_the_payload(self):
        for i in range(25):
            self._outbox(
                due_seconds_ago=301,
                tag=f"bounded-{i}",
                payload={"secret_token": f"token-{i}"},
            )
        self.assertTrue(alerts.check_notification_backlog(now=self.now))
        body = mail.outbox[0].body
        self.assertIn("Stale claimable outbox rows: 25", body)
        self.assertEqual(
            body.count("- outbox pk="), alerts.NOTIFICATION_BACKLOG_LINE_LIMIT
        )
        self.assertNotIn("secret_token", body)
        self.assertNotIn("token-", body)

    def test_dead_rows_are_summarized(self):
        dead_outbox = self._outbox(
            status=NotificationOutbox.Status.DEAD, tag="dead-outbox"
        )
        dead_intent = self._intent(status=NotificationIntent.Status.DEAD, tag="dead")
        self.assertTrue(alerts.check_notification_backlog(now=self.now))
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertIn("Dead-lettered rows still present: outbox 1, intents 1", body)
        self.assertIn(f"outbox pk={dead_outbox.pk}", body)
        self.assertIn(f"dead intent pk={dead_intent.pk}", body)

    def test_no_recipients_returns_false_and_sends_nothing(self):
        self._outbox(due_seconds_ago=301, tag="norecip")
        with override_settings(ALERT_RECIPIENTS=""):
            self.assertFalse(alerts.check_notification_backlog(now=self.now))
        self.assertEqual(len(mail.outbox), 0)


@tag("alerts")
class PurgeNotificationBacklogTests(ApiTestCase):
    LOGGER = "ops.management.commands.purge_notification_outbox"

    def setUp(self):
        mail.outbox.clear()
        caches["alerts"].clear()
        self._override = isolated_alert_cache(ALERT_RECIPIENTS="staff@x.com")
        self._override.enable()

    def tearDown(self):
        # Clear the isolated cache while the override still selects it.
        caches["alerts"].clear()
        self._override.disable()
        mail.outbox.clear()

    def _expired(self, status, tag):
        return NotificationOutbox.objects.create(
            event_type="order.paid",
            dedup_key=f"purge-{tag}-{timezone.now().isoformat()}",
            payload={},
            status=status,
            expires_at=timezone.now() - timedelta(seconds=1),
        )

    def test_purge_of_an_expired_pending_row_logs_and_alerts_once(self):
        row = self._expired(NotificationOutbox.Status.PENDING, "pending")
        with self.assertLogs(self.LOGGER, level="ERROR") as logs:
            call_command("purge_notification_outbox", verbosity=0)
        self.assertFalse(NotificationOutbox.objects.filter(pk=row.pk).exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Notification backlog alert")
        self.assertIn("retention purge deleted 1", mail.outbox[0].body)
        self.assertIn(f"outbox pk={row.pk}", mail.outbox[0].body)
        log_output = "\n".join(logs.output)
        self.assertIn("deleting 1 expired undelivered", log_output)
        self.assertIn(f"pk={row.pk}", log_output)

    def test_purge_of_an_expired_sent_row_is_quiet(self):
        row = self._expired(NotificationOutbox.Status.SENT, "sent")
        with self.assertNoLogs(self.LOGGER, level="ERROR"):
            call_command("purge_notification_outbox", verbosity=0)
        self.assertFalse(NotificationOutbox.objects.filter(pk=row.pk).exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_the_evidence_is_logged_before_a_crashing_delete(self):
        from django.db.models.query import QuerySet

        row = self._expired(NotificationOutbox.Status.PENDING, "crash")
        with mock.patch.object(QuerySet, "delete", side_effect=RuntimeError("crash")):
            with self.assertLogs(self.LOGGER, level="ERROR") as logs:
                with self.assertRaises(RuntimeError):
                    call_command("purge_notification_outbox", verbosity=0)
        output = "\n".join(logs.output)
        self.assertIn("deleting 1 expired undelivered", output)
        self.assertIn(f"pk={row.pk}", output)
        # The atomic delete rolled back; the row is still there for the operator.
        self.assertTrue(NotificationOutbox.objects.filter(pk=row.pk).exists())


@tag("alerts")
class SendFailureContractTests(ApiTestCase):
    def test_send_failure_is_logged_and_swallowed(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            with mock.patch.object(
                notifications,
                "send_email",
                side_effect=Exception("smtp down"),
            ):
                with self.assertLogs("ops.alerts", level="ERROR") as logs:
                    sent = alerts.notify_low_stock(
                        [{"id": 1, "name": "Rose Aurum", "stock": 2}]
                    )
        self.assertFalse(sent)
        self.assertIn("smtp down", "\n".join(logs.output))

    def test_cache_get_failure_attempts_alert_and_logs_exception(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            with mock.patch.object(
                caches["alerts"], "get", side_effect=Exception("cache get down")
            ):
                with self.assertLogs("ops.alerts", level="ERROR") as logs:
                    sent = alerts.notify_low_stock(
                        [{"id": 1, "name": "Rose Aurum", "stock": 2}]
                    )
        self.assertTrue(sent)
        self.assertEqual(len(mail.outbox), 1)
        output = "\n".join(logs.output)
        self.assertIn("cache get down", output)
        self.assertIn("attempting alert despite cache failure", output)
        # A failed get must not skip the marker write for a healthy set path.
        self.assertIsNotNone(caches["alerts"].get("alerts:cooldown:low_stock"))

    def test_cache_set_failure_attempts_alert_and_logs_exception(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            with mock.patch.object(
                caches["alerts"], "set", side_effect=Exception("cache set down")
            ):
                with self.assertLogs("ops.alerts", level="ERROR") as logs:
                    sent = alerts.notify_low_stock(
                        [{"id": 1, "name": "Rose Aurum", "stock": 2}]
                    )
        self.assertTrue(sent)
        self.assertEqual(len(mail.outbox), 1)
        output = "\n".join(logs.output)
        self.assertIn("cache set down", output)
        self.assertIn("attempting alert despite cache failure", output)

    def test_one_bad_recipient_does_not_abandon_the_staff_list(self):
        attempts = []

        def send_email(alert_key, context, subject, recipient):
            attempts.append(recipient)
            if recipient == "down@x.com":
                raise Exception("smtp refused")
            return None

        with alert_recipients("down@x.com, up@x.com"):
            _clear_cooldowns()
            with mock.patch.object(notifications, "send_email", side_effect=send_email):
                with self.assertLogs("ops.alerts", level="ERROR") as logs:
                    sent = alerts.notify_low_stock(
                        [{"id": 1, "name": "Rose Aurum", "stock": 2}]
                    )
        self.assertEqual(attempts, ["down@x.com", "up@x.com"])
        self.assertTrue(sent)
        self.assertIn("smtp refused", "\n".join(logs.output))

    def test_all_recipients_failing_reports_false(self):
        with alert_recipients("a@x.com, b@x.com"):
            _clear_cooldowns()
            with mock.patch.object(
                notifications,
                "send_email",
                side_effect=Exception("smtp down"),
            ):
                with self.assertLogs("ops.alerts", level="ERROR"):
                    sent = alerts.notify_low_stock(
                        [{"id": 1, "name": "Rose Aurum", "stock": 2}]
                    )
        self.assertFalse(sent)

    def test_send_backstop_swallows_a_failure_outside_the_recipient_loop(self):
        _clear_cooldowns()
        with mock.patch.object(
            alerts, "_recipients", side_effect=Exception("settings broke")
        ):
            with self.assertLogs("ops.alerts", level="ERROR") as logs:
                sent = alerts._send("low_stock", {"detail": "x"}, "Subject")
        self.assertFalse(sent)
        self.assertIn("settings broke", "\n".join(logs.output))


@tag("alerts")
class CooldownBackendTests(ApiTestCase):
    def test_cooldown_marker_lives_on_the_alerts_alias(self):
        with alert_recipients("staff@x.com"):
            _clear_cooldowns()
            alerts.notify_low_stock([{"id": 1, "name": "Rose Aurum", "stock": 2}])
        self.assertIsNotNone(caches["alerts"].get("alerts:cooldown:low_stock"))
        self.assertIsNone(cache.get("alerts:cooldown:low_stock"))

    def test_alerts_alias_is_distinct_from_the_default_alias(self):
        self.assertIsNot(caches["alerts"], caches["default"])
