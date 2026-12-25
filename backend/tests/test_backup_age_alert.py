import io
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.cache import caches
from django.core.management import CommandError, call_command
from django.test import override_settings, tag
from django.utils import timezone

from common import notifications
from common.models import AuditEvent
from common.roles import ROLE_FINANCE
from common.testing import ApiTestCase
from ops import alerts
from ops.management.commands import backup_db
from orders.models import Order

EVENT = "staff.backup_succeeded"
STAFF = "staff@x.com"


def later(hours):
    return timezone.now() + timedelta(hours=hours)


def place_order(hours_ago=0):
    user, _ = User.objects.get_or_create(username="buyer")
    order = Order.objects.create(user=user, total_amount=1)
    Order.objects.filter(pk=order.pk).update(created_at=later(-hours_ago))


def record_success(hours_ago=0):
    with mock.patch.object(timezone, "now", return_value=later(-hours_ago)):
        AuditEvent.record(EVENT)


class AlertCase(ApiTestCase):
    def setUp(self):
        super().setUp()
        override = override_settings(
            ALERT_RECIPIENTS=STAFF,
            BACKUP_ALERT_MAX_AGE_HOURS=26,
            DEBUG=False,
            CACHES={
                **settings.CACHES,
                "alerts": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "backup-age-test",
                },
            },
        )
        override.enable()
        self.addCleanup(override.disable)
        caches["alerts"].clear()
        mail.outbox.clear()


@tag("alerts")
class BackupAgeAlertTests(AlertCase):
    def test_a_recent_success_is_quiet(self):
        place_order(hours_ago=100)
        record_success()

        self.assertFalse(alerts.check_backup_age(now=later(25)))
        self.assertEqual(mail.outbox, [])

    def test_a_stale_success_mails_staff(self):
        record_success()

        self.assertTrue(alerts.check_backup_age(now=later(27)))
        self.assertEqual([m.to for m in mail.outbox], [[STAFF]])
        self.assertEqual(mail.outbox[0].subject, "Database backup is out of date")
        self.assertIn("more than 26 hours ago", mail.outbox[0].body)

    def test_the_newest_success_counts(self):
        record_success(hours_ago=100)
        record_success(hours_ago=1)

        self.assertFalse(alerts.check_backup_age())

    def test_never_recorded_without_orders_is_quiet(self):
        self.assertFalse(alerts.check_backup_age(now=later(1000)))
        self.assertEqual(mail.outbox, [])

    def test_never_recorded_on_a_new_store_is_quiet(self):
        place_order(hours_ago=25)

        self.assertFalse(alerts.check_backup_age())

    def test_never_recorded_with_an_old_first_order_mails(self):
        place_order(hours_ago=27)
        place_order(hours_ago=1)

        self.assertTrue(alerts.check_backup_age())
        self.assertIn("ever been recorded", mail.outbox[0].body)

    def test_the_age_can_be_overridden(self):
        record_success()
        with override_settings(BACKUP_ALERT_MAX_AGE_HOURS=72):
            self.assertFalse(alerts.check_backup_age(now=later(71)))
            self.assertTrue(alerts.check_backup_age(now=later(73)))

    def test_zero_turns_it_off(self):
        place_order(hours_ago=100)
        record_success(hours_ago=100)
        with override_settings(BACKUP_ALERT_MAX_AGE_HOURS=0):
            self.assertFalse(alerts.check_backup_age())
        self.assertEqual(mail.outbox, [])

    def test_a_development_install_is_quiet(self):
        record_success(hours_ago=100)
        with override_settings(DEBUG=True):
            self.assertFalse(alerts.check_backup_age())
        self.assertEqual(mail.outbox, [])

    def test_no_recipients_marks_no_cooldown(self):
        record_success(hours_ago=100)
        with override_settings(ALERT_RECIPIENTS=""):
            self.assertFalse(alerts.check_backup_age())
        self.assertTrue(alerts.check_backup_age())

    def test_a_second_tick_is_in_cooldown(self):
        record_success(hours_ago=100)

        self.assertTrue(alerts.check_backup_age())
        self.assertFalse(alerts.check_backup_age())
        self.assertEqual(len(mail.outbox), 1)

    def test_a_delivered_mail_is_not_repeated_for_hours(self):
        record_success(hours_ago=100)
        cache = caches["alerts"]
        with mock.patch.object(cache, "set", wraps=cache.set) as marked:
            alerts.check_backup_age()

        self.assertEqual(marked.call_args.kwargs["timeout"], 6 * 3600)

    def test_a_failed_send_keeps_only_the_default_cooldown(self):
        record_success(hours_ago=100)
        cache = caches["alerts"]
        with (
            mock.patch.object(cache, "set", wraps=cache.set) as marked,
            mock.patch.object(
                notifications, "send_email", side_effect=OSError("smtp down")
            ),
        ):
            self.assertFalse(alerts.check_backup_age())

        self.assertEqual(
            marked.call_args.kwargs["timeout"], settings.ALERT_COOLDOWN_SECONDS
        )

    def test_the_drain_tick_runs_the_check(self):
        record_success(hours_ago=100)

        call_command("drain_notification_outbox", stdout=io.StringIO())

        self.assertIn(
            "Database backup is out of date", [m.subject for m in mail.outbox]
        )


@tag("alerts")
class BackupRecordingTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.source = self.directory / "store.sqlite3"
        with closing(sqlite3.connect(self.source)) as handle:
            handle.execute("CREATE TABLE t (x)")

    def backup(self, source=None, **options):
        entry = {
            "ENGINE": backup_db.SQLITE_ENGINE,
            "NAME": str(source or self.source),
        }
        err = io.StringIO()
        with mock.patch.object(backup_db.Command, "_connection", return_value=entry):
            call_command(
                "backup_db",
                output_dir=str(self.directory / "out"),
                stdout=io.StringIO(),
                stderr=err,
                **options,
            )
        return err.getvalue()

    def recorded(self):
        return AuditEvent.objects.filter(event_type=EVENT)

    def test_a_good_backup_is_recorded(self):
        self.backup()

        [event] = self.recorded()
        self.assertTrue((self.directory / "out" / event.detail["artifact"]).is_file())

    def test_a_failed_dump_records_nothing(self):
        with self.assertRaises(CommandError):
            self.backup(source=self.directory / "missing.sqlite3")

        self.assertFalse(self.recorded().exists())

    def test_a_failed_manifest_records_nothing(self):
        with mock.patch.object(
            backup_db.Command, "_write_manifest", side_effect=OSError("full")
        ):
            with self.assertRaises(CommandError):
                self.backup()

        self.assertFalse(self.recorded().exists())

    def test_runs_that_back_nothing_up_record_nothing(self):
        (self.directory / "out").mkdir()
        self.backup(dry_run=True)
        self.backup(prune_only=True)
        self.backup(database="replica")

        self.assertFalse(self.recorded().exists())

    def test_a_dump_that_retention_removed_is_not_recorded(self):
        out = self.directory / "out"
        out.mkdir()
        # A later-named dump (clock set back) makes keep=1 prune the new one.
        (out / "cartwright-29990101T000000Z.sqlite3").write_bytes(
            backup_db.SIGNATURES[backup_db.SQLITE_SUFFIX]
        )

        self.backup(keep=1)

        self.assertFalse(self.recorded().exists())

    def test_failing_to_record_keeps_the_backup_and_logs(self):
        with mock.patch.object(AuditEvent, "record", side_effect=RuntimeError("db")):
            with self.assertLogs("ops.backup", "ERROR"):
                err = self.backup()

        self.assertIn("could not be recorded", err)
        self.assertEqual(len(list((self.directory / "out").glob("*.sqlite3"))), 1)


class BackupAgeHealthTests(ApiTestCase):
    def detail(self):
        reader = User.objects.create_user("reader", is_staff=True)
        reader.groups.add(Group.objects.get_or_create(name=ROLE_FINANCE)[0])
        self.client.force_authenticate(reader)
        response = self.client.get("/api/v1/admin/health/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["checks"]

    def test_staff_detail_shows_the_age(self):
        record_success(hours_ago=30)

        self.assertEqual(self.detail()["backup_age_hours"], 30)
        public = self.client.get("/health/").json()
        self.assertNotIn("backup_age_hours", public["checks"])

    def test_no_age_before_the_first_success(self):
        self.assertNotIn("backup_age_hours", self.detail())
