"""Issue #263: transition_totp_key_label re-encrypts TOTP secrets written
under the pre-rewrite derivation label (perfume-store/...) under the current
key (cartwright-store/... when derived). Oracles restate both labels and the
sha256 derivation independently of the code under test."""

import base64
import hashlib
from io import StringIO

from cryptography.fernet import Fernet, InvalidToken
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import TOTPDevice
from common import totp
from common.models import AuditEvent

OLD_LABEL = b"perfume-store/totp-encryption-key/v1:"
NEW_LABEL = b"cartwright-store/totp-encryption-key/v1:"
TEST_SECRET_KEY = "label-transition-test-secret-key"
EVENT_TYPE = "auth.totp_label_transitioned"


def _derived_key(label, secret):
    digest = hashlib.sha256(label + secret.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii")


OLD_KEY = _derived_key(OLD_LABEL, TEST_SECRET_KEY)
NEW_KEY = _derived_key(NEW_LABEL, TEST_SECRET_KEY)
OTHER_KEY = Fernet.generate_key().decode("ascii")
EXPLICIT_KEY = Fernet.generate_key().decode("ascii")

S_OLD = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
S_NEW = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
S_LEGACY = "MZXW6MZXW6MZXW6MZXW6MZXW6MZXW6MZX"
S_CORRUPT = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


def _token(key, plaintext):
    return Fernet(key.encode("ascii")).encrypt(plaintext.encode()).decode()


def _raw(pk):
    table = connection.ops.quote_name(TOTPDevice._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT secret FROM {table} WHERE id = %s", [pk])
        return cursor.fetchone()[0]


def _write_raw(pk, value):
    table = connection.ops.quote_name(TOTPDevice._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(f"UPDATE {table} SET secret = %s WHERE id = %s", [value, pk])


@override_settings(SECRET_KEY=TEST_SECRET_KEY, TOTP_ENCRYPTION_KEY=NEW_KEY)
class LabelTransitionTests(TestCase):
    def _device(self, username, raw_value):
        user = User.objects.create_user(username=username, password="x")
        device = TOTPDevice.objects.create(
            user=user, secret=S_OLD, enabled=True, confirmed_at=timezone.now()
        )
        _write_raw(device.pk, raw_value)
        return user, device

    def _run(self, *flags):
        out = StringIO()
        call_command("transition_totp_key_label", *flags, stdout=out)
        return out.getvalue()

    def setUp(self):
        self.user_old, self.dev_old = self._device("ltold", _token(OLD_KEY, S_OLD))
        self.user_new, self.dev_new = self._device("ltnew", _token(NEW_KEY, S_NEW))
        self.user_leg, self.dev_leg = self._device("ltleg", S_LEGACY)
        self.user_empty, self.dev_empty = self._device("ltemp", "")

    def test_dry_run_reports_and_changes_nothing(self):
        before = {
            d.pk: _raw(d.pk)
            for d in (self.dev_old, self.dev_new, self.dev_leg, self.dev_empty)
        }
        for flags in ((), ("--dry-run",)):
            out = self._run(*flags)
            self.assertIn(
                "mode=dry-run total=4 already_new=1 transitioned=1 legacy=1 "
                "corrupt=0 empty=1 failed=0",
                out,
            )
            for pk, raw in before.items():
                self.assertEqual(_raw(pk), raw)
        self.assertEqual(AuditEvent.objects.filter(event_type=EVENT_TYPE).count(), 0)

    def test_apply_transitions_old_keeps_new_and_legacy_and_audits(self):
        new_raw_before = _raw(self.dev_new.pk)
        out = self._run("--apply")
        self.assertIn(
            "mode=apply total=4 already_new=1 transitioned=1 legacy=1 "
            "corrupt=0 empty=1 failed=0",
            out,
        )
        raw_old = _raw(self.dev_old.pk)
        self.assertEqual(
            Fernet(NEW_KEY.encode()).decrypt(raw_old.encode()).decode(), S_OLD
        )
        with self.assertRaises(InvalidToken):
            Fernet(OLD_KEY.encode()).decrypt(raw_old.encode())
        self.assertEqual(_raw(self.dev_new.pk), new_raw_before)
        raw_leg = _raw(self.dev_leg.pk)
        self.assertNotEqual(raw_leg, S_LEGACY)
        self.assertEqual(
            Fernet(NEW_KEY.encode()).decrypt(raw_leg.encode()).decode(), S_LEGACY
        )
        with self.assertRaises(InvalidToken):
            Fernet(OLD_KEY.encode()).decrypt(raw_leg.encode())
        self.assertEqual(_raw(self.dev_empty.pk), "")
        events = list(AuditEvent.objects.filter(event_type=EVENT_TYPE))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].category, "auth")
        self.assertEqual(events[0].source, "system")
        self.assertEqual(
            events[0].detail,
            {
                "mode": "apply",
                "total": 4,
                "already_new": 1,
                "transitioned": 1,
                "legacy": 1,
                "corrupt": 0,
                "empty": 1,
                "failed": 0,
            },
        )
        for needle in (OLD_KEY, NEW_KEY, S_OLD, S_NEW, S_LEGACY):
            self.assertNotIn(needle, out)
            self.assertNotIn(needle, str(events[0].detail))

    def test_post_transition_verify_path(self):
        self._run("--apply")
        device = TOTPDevice.active_for(self.user_old)
        self.assertIsNotNone(device)
        self.assertEqual(device.secret, S_OLD)
        code = totp.totp(S_OLD, 59)
        self.assertIsNotNone(
            totp.verify_code(device.secret, code, 59, last_used_counter=None)
        )

    def test_double_run_second_is_noop(self):
        self._run("--apply")
        snapshot = {
            d.pk: _raw(d.pk)
            for d in (self.dev_old, self.dev_new, self.dev_leg, self.dev_empty)
        }
        out = self._run("--apply")
        self.assertIn(
            "mode=apply total=4 already_new=3 transitioned=0 legacy=0 "
            "corrupt=0 empty=1 failed=0",
            out,
        )
        for pk, raw in snapshot.items():
            self.assertEqual(_raw(pk), raw)

    def test_undecryptable_row_reported_untouched_good_rows_transition(self):
        _, dev_bad = self._device("ltbad", _token(OTHER_KEY, S_CORRUPT))
        bad_raw = _raw(dev_bad.pk)
        out = StringIO()
        with self.assertLogs(
            "accounts.management.commands.transition_totp_key_label",
            level="WARNING",
        ) as logs:
            with self.assertRaises(CommandError) as caught:
                call_command("transition_totp_key_label", "--apply", stdout=out)
        self.assertIn(
            "mode=apply total=5 already_new=1 transitioned=1 legacy=1 "
            "corrupt=1 empty=1 failed=0",
            out.getvalue(),
        )
        self.assertIn("corrupt=1", str(caught.exception))
        self.assertTrue(any(str(dev_bad.pk) in r.getMessage() for r in logs.records))
        self.assertEqual(_raw(dev_bad.pk), bad_raw)
        self.assertEqual(
            Fernet(NEW_KEY.encode()).decrypt(_raw(self.dev_old.pk).encode()).decode(),
            S_OLD,
        )
        for needle in (OLD_KEY, NEW_KEY, S_OLD, S_NEW, S_LEGACY, S_CORRUPT):
            self.assertNotIn(needle, out.getvalue())
            self.assertNotIn(needle, str(caught.exception))
            for record in logs.records:
                self.assertNotIn(needle, record.getMessage())

    def test_explicit_new_key_is_the_target_not_the_derived_new_key(self):
        # With an explicit configured key the "new" side is that key, not a
        # fresh derivation: the old-label row lands on EXPLICIT, legacy too,
        # and the derived-NEW row is neither new nor old here, so it is
        # reported corrupt and left byte-identical.
        new_raw_before = _raw(self.dev_new.pk)
        out = StringIO()
        with override_settings(TOTP_ENCRYPTION_KEY=EXPLICIT_KEY):
            with self.assertRaises(CommandError):
                call_command("transition_totp_key_label", "--apply", stdout=out)
        self.assertIn(
            "mode=apply total=4 already_new=0 transitioned=1 legacy=1 "
            "corrupt=1 empty=1 failed=0",
            out.getvalue(),
        )
        self.assertEqual(
            Fernet(EXPLICIT_KEY.encode())
            .decrypt(_raw(self.dev_old.pk).encode())
            .decode(),
            S_OLD,
        )
        self.assertEqual(
            Fernet(EXPLICIT_KEY.encode())
            .decrypt(_raw(self.dev_leg.pk).encode())
            .decode(),
            S_LEGACY,
        )
        self.assertEqual(_raw(self.dev_new.pk), new_raw_before)


class LabelTransitionRailTests(TestCase):
    def _device(self, username, raw_value):
        user = User.objects.create_user(username=username, password="x")
        device = TOTPDevice.objects.create(
            user=user, secret=S_OLD, enabled=True, confirmed_at=timezone.now()
        )
        _write_raw(device.pk, raw_value)
        return device

    def test_all_corrupt_aborts_before_any_write(self):
        d1 = self._device("ltra1", _token(OTHER_KEY, S_OLD))
        d2 = self._device("ltra2", _token(OTHER_KEY, S_NEW))
        before = {d1.pk: _raw(d1.pk), d2.pk: _raw(d2.pk)}
        out = StringIO()
        with override_settings(SECRET_KEY=TEST_SECRET_KEY, TOTP_ENCRYPTION_KEY=NEW_KEY):
            with self.assertRaises(CommandError):
                call_command("transition_totp_key_label", "--apply", stdout=out)
        self.assertIn(
            "mode=apply total=2 already_new=0 transitioned=0 legacy=0 "
            "corrupt=2 empty=0 failed=0",
            out.getvalue(),
        )
        for pk, raw in before.items():
            self.assertEqual(_raw(pk), raw)
        self.assertEqual(AuditEvent.objects.filter(event_type=EVENT_TYPE).count(), 0)

    def test_empty_secret_key_refuses_before_any_write(self):
        device = self._device("ltra3", _token(OLD_KEY, S_OLD))
        before = _raw(device.pk)
        out = StringIO()
        with override_settings(SECRET_KEY="", TOTP_ENCRYPTION_KEY=NEW_KEY):
            with self.assertRaises(CommandError) as caught:
                call_command("transition_totp_key_label", "--apply", stdout=out)
        self.assertIn("SECRET_KEY", str(caught.exception))
        self.assertEqual(_raw(device.pk), before)

    def test_apply_and_dry_run_together_rejected(self):
        with override_settings(SECRET_KEY=TEST_SECRET_KEY, TOTP_ENCRYPTION_KEY=NEW_KEY):
            with self.assertRaises(CommandError):
                call_command(
                    "transition_totp_key_label",
                    "--apply",
                    "--dry-run",
                    stdout=StringIO(),
                )
