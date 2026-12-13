"""Issue #62 partial: rotate_totp_encryption_key re-encrypts TOTP secrets
(env-only keys, dry-run default, per-row conditional writes)."""

import base64
import json
import logging
import os
from io import StringIO
from unittest import mock

from cryptography.fernet import Fernet, InvalidToken
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.management.commands.rotate_totp_encryption_key import Command
from accounts.models import TOTPDevice
from common import totp
from common.fields import get_fernet
from common.sentry import init_sentry

OLD_KEY = Fernet.generate_key().decode("ascii")
NEW_KEY = Fernet.generate_key().decode("ascii")
WRONG_KEY = Fernet.generate_key().decode("ascii")
OTHER_KEY = Fernet.generate_key().decode("ascii")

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


class RotationFixtureMixin:
    def _device(self, username, raw_value):
        user = User.objects.create_user(username=username, password="x")
        device = TOTPDevice.objects.create(
            user=user, secret=S_OLD, enabled=True, confirmed_at=timezone.now()
        )
        _write_raw(device.pk, raw_value)
        return user, device

    def _env(self, old=OLD_KEY, new=NEW_KEY):
        return mock.patch.dict(
            os.environ,
            {"TOTP_ROTATION_OLD_KEY": old, "TOTP_ROTATION_NEW_KEY": new},
        )

    def _run(self, *flags):
        out = StringIO()
        call_command("rotate_totp_encryption_key", *flags, stdout=out)
        return out.getvalue()


class RotateTotpEncryptionKeyTests(RotationFixtureMixin, TestCase):
    def setUp(self):
        self.user_old, self.dev_old = self._device("rotold", _token(OLD_KEY, S_OLD))
        self.user_new, self.dev_new = self._device("rotnew", _token(NEW_KEY, S_NEW))
        self.user_leg, self.dev_leg = self._device("rotleg", S_LEGACY)
        self.user_empty, self.dev_empty = self._device("rotemp", "")

    def test_dry_run_default_writes_nothing_and_counts(self):
        before = {
            d.pk: _raw(d.pk)
            for d in (self.dev_old, self.dev_new, self.dev_leg, self.dev_empty)
        }
        with self._env():
            # Default (no flags) and explicit --dry-run behave identically.
            for flags in ((), ("--dry-run",)):
                out = self._run(*flags)
                self.assertIn(
                    "mode=dry-run total=4 already_new=1 rotated=1 legacy=1 "
                    "corrupt=0 empty=1 failed=0",
                    out,
                )
                for pk, raw in before.items():
                    self.assertEqual(_raw(pk), raw)

    def test_apply_rotates_old_and_legacy_keeps_new_untouched(self):
        new_raw_before = _raw(self.dev_new.pk)
        with self._env():
            out = self._run("--apply")
        self.assertIn(
            "mode=apply total=4 already_new=1 rotated=1 legacy=1 "
            "corrupt=0 empty=1 failed=0",
            out,
        )
        # Old row: decrypts under NEW to the original secret, OLD now fails.
        raw_old = _raw(self.dev_old.pk)
        self.assertEqual(
            Fernet(NEW_KEY.encode()).decrypt(raw_old.encode()).decode(), S_OLD
        )
        with self.assertRaises(InvalidToken):
            Fernet(OLD_KEY.encode()).decrypt(raw_old.encode())
        # Already-new row byte-identical.
        self.assertEqual(_raw(self.dev_new.pk), new_raw_before)
        # Legacy plaintext row encrypted under NEW only.
        raw_leg = _raw(self.dev_leg.pk)
        self.assertNotEqual(raw_leg, S_LEGACY)
        self.assertEqual(
            Fernet(NEW_KEY.encode()).decrypt(raw_leg.encode()).decode(), S_LEGACY
        )
        with self.assertRaises(InvalidToken):
            Fernet(OLD_KEY.encode()).decrypt(raw_leg.encode())
        self.assertEqual(_raw(self.dev_empty.pk), "")

    def test_post_rotation_verify_path_with_new_key_configured(self):
        with self._env():
            self._run("--apply")
        with override_settings(TOTP_ENCRYPTION_KEY=NEW_KEY):
            device = TOTPDevice.active_for(self.user_old)
            self.assertIsNotNone(device)
            self.assertEqual(device.secret, S_OLD)
            code = totp.totp(S_OLD, 59)
            self.assertIsNotNone(
                totp.verify_code(device.secret, code, 59, last_used_counter=None)
            )
            wrong = "000000" if code != "000000" else "111111"
            self.assertIsNone(totp.verify_code(device.secret, wrong, 59))
            # Legacy row also verifies under the new configured key.
            legacy = TOTPDevice.objects.get(pk=self.dev_leg.pk)
            self.assertEqual(legacy.secret, S_LEGACY)

    def test_rerun_is_noop(self):
        with self._env():
            self._run("--apply")
            snapshot = {
                d.pk: _raw(d.pk)
                for d in (self.dev_old, self.dev_new, self.dev_leg, self.dev_empty)
            }
            out = self._run("--apply")
        self.assertIn(
            "mode=apply total=4 already_new=3 rotated=0 legacy=0 "
            "corrupt=0 empty=1 failed=0",
            out,
        )
        for pk, raw in snapshot.items():
            self.assertEqual(_raw(pk), raw)

    def test_mixed_corrupt_counted_and_exit_nonzero_good_rows_rotate(self):
        _, dev_bad = self._device("rotbad", _token(OTHER_KEY, S_CORRUPT))
        bad_raw = _raw(dev_bad.pk)
        with self._env():
            with self.assertRaises(CommandError):
                self._run("--apply")
        # Good rows rotated; corrupt row untouched (never re-encrypted).
        self.assertEqual(
            Fernet(NEW_KEY.encode()).decrypt(_raw(self.dev_old.pk).encode()).decode(),
            S_OLD,
        )
        self.assertEqual(_raw(dev_bad.pk), bad_raw)

    def test_secret_absence_in_stdout_logs_and_error(self):
        _, dev_bad = self._device("rotbad2", _token(OTHER_KEY, S_CORRUPT))
        out = StringIO()
        with self._env():
            with self.assertLogs(
                "accounts.management.commands.rotate_totp_encryption_key",
                level="WARNING",
            ) as logs:
                with self.assertRaises(CommandError) as caught:
                    call_command("rotate_totp_encryption_key", "--apply", stdout=out)
        haystacks = [out.getvalue(), str(caught.exception)] + [
            r.getMessage() for r in logs.records
        ]
        for needle in (OLD_KEY, NEW_KEY, S_OLD, S_NEW, S_LEGACY, S_CORRUPT):
            for text in haystacks:
                self.assertNotIn(needle, text)
        self.assertIn(
            "mode=apply total=5 already_new=1 rotated=1 legacy=1 "
            "corrupt=1 empty=1 failed=0",
            out.getvalue(),
        )
        self.assertTrue(any(str(dev_bad.pk) in r.getMessage() for r in logs.records))


class RotateInterruptionTests(RotationFixtureMixin, TestCase):
    def test_failed_write_counted_then_rerun_completes_remaining(self):
        _, d1 = self._device("int1", _token(OLD_KEY, S_OLD))
        _, d2 = self._device("int2", _token(OLD_KEY, S_NEW))
        _, d3 = self._device("int3", _token(OLD_KEY, S_LEGACY))
        original = Command._write_row
        blown = []

        def flaky(self, pk, expected_raw, token):
            if pk == d2.pk and not blown:
                blown.append(pk)
                raise RuntimeError("simulated interruption")
            return original(self, pk, expected_raw, token)

        with self._env():
            with mock.patch.object(Command, "_write_row", flaky):
                out = StringIO()
                with self.assertRaises(CommandError):
                    call_command("rotate_totp_encryption_key", "--apply", stdout=out)
            self.assertIn(
                "mode=apply total=3 already_new=0 rotated=2 legacy=0 "
                "corrupt=0 empty=0 failed=1",
                out.getvalue(),
            )
            # d1/d3 rotated, d2 still under OLD (resumable mixed state).
            self.assertEqual(
                Fernet(NEW_KEY.encode()).decrypt(_raw(d1.pk).encode()).decode(),
                S_OLD,
            )
            self.assertEqual(
                Fernet(OLD_KEY.encode()).decrypt(_raw(d2.pk).encode()).decode(),
                S_NEW,
            )
            out2 = self._run("--apply")
        self.assertIn(
            "mode=apply total=3 already_new=2 rotated=1 legacy=0 "
            "corrupt=0 empty=0 failed=0",
            out2,
        )
        self.assertEqual(
            Fernet(NEW_KEY.encode()).decrypt(_raw(d2.pk).encode()).decode(), S_NEW
        )


class RotateConcurrentChangeTests(RotationFixtureMixin, TestCase):
    def test_row_changed_under_us_counted_failed_and_left_untouched(self):
        _, d1 = self._device("cc1", _token(OLD_KEY, S_OLD))
        _, d2 = self._device("cc2", _token(OLD_KEY, S_NEW))
        original = Command._write_row

        def losing(self, pk, expected_raw, token):
            if pk == d1.pk:
                # Concurrent writer between scan and write: the real
                # conditional UPDATE must match 0 rows and report False.
                _write_raw(pk, _token(OTHER_KEY, S_CORRUPT))
            return original(self, pk, expected_raw, token)

        with self._env():
            # Also pin get_fernet() delegation to the configured key.
            with override_settings(TOTP_ENCRYPTION_KEY=NEW_KEY):
                self.assertEqual(
                    get_fernet().decrypt(_token(NEW_KEY, S_OLD).encode()).decode(),
                    S_OLD,
                )
            with override_settings(TOTP_ENCRYPTION_KEY=""):
                with self.assertRaises(ImproperlyConfigured):
                    get_fernet()
            with mock.patch.object(Command, "_write_row", losing):
                out = StringIO()
                with self.assertRaises(CommandError):
                    call_command("rotate_totp_encryption_key", "--apply", stdout=out)
        self.assertIn(
            "mode=apply total=2 already_new=0 rotated=1 legacy=0 "
            "corrupt=0 empty=0 failed=1",
            out.getvalue(),
        )
        # Concurrent value preserved; rotation never overwrote it.
        self.assertEqual(
            Fernet(OTHER_KEY.encode()).decrypt(_raw(d1.pk).encode()).decode(),
            S_CORRUPT,
        )
        self.assertEqual(
            Fernet(NEW_KEY.encode()).decrypt(_raw(d2.pk).encode()).decode(), S_NEW
        )


class RotateSafetyRailTests(RotationFixtureMixin, TestCase):
    def test_wrong_old_key_zero_decryptable_aborts_before_any_write(self):
        _, d1 = self._device("wo1", _token(OLD_KEY, S_OLD))
        _, d2 = self._device("wo2", _token(OLD_KEY, S_NEW))
        before = {d1.pk: _raw(d1.pk), d2.pk: _raw(d2.pk)}
        with self._env(old=WRONG_KEY):
            out = StringIO()
            with self.assertRaises(CommandError):
                call_command("rotate_totp_encryption_key", "--apply", stdout=out)
        self.assertIn(
            "mode=apply total=2 already_new=0 rotated=0 legacy=0 "
            "corrupt=2 empty=0 failed=0",
            out.getvalue(),
        )
        for pk, raw in before.items():
            self.assertEqual(_raw(pk), raw)

    def test_missing_env_key_fails_loudly(self):
        _, d1 = self._device("mk1", _token(OLD_KEY, S_OLD))
        before = _raw(d1.pk)
        with mock.patch.dict(
            os.environ, {"TOTP_ROTATION_OLD_KEY": OLD_KEY}, clear=True
        ):
            with self.assertRaises(CommandError):
                self._run("--apply")
        with mock.patch.dict(
            os.environ, {"TOTP_ROTATION_NEW_KEY": NEW_KEY}, clear=True
        ):
            with self.assertRaises(CommandError):
                self._run("--apply")
        self.assertEqual(_raw(d1.pk), before)

    def test_equal_old_new_keys_rejected(self):
        _, d1 = self._device("eq1", _token(OLD_KEY, S_OLD))
        before = _raw(d1.pk)
        with self._env(old=OLD_KEY, new=OLD_KEY):
            with self.assertRaises(CommandError):
                self._run("--apply")
        # Same key bytes in standard (not urlsafe) base64 are still equal keys.
        standard = base64.b64encode(base64.urlsafe_b64decode(OLD_KEY.encode()))
        with self._env(old=standard.decode("ascii"), new=OLD_KEY):
            with self.assertRaises(CommandError):
                self._run("--apply")
        self.assertEqual(_raw(d1.pk), before)

    def test_malformed_key_rejected_without_printing_it(self):
        _, d1 = self._device("mf1", _token(OLD_KEY, S_OLD))
        with self._env(new="garbage-not-a-key"):
            with self.assertRaises(CommandError) as caught:
                self._run("--apply")
        self.assertNotIn("garbage-not-a-key", str(caught.exception))
        with self._env(old="garbage-old-key"):
            with self.assertRaises(CommandError) as caught:
                self._run("--apply")
        self.assertNotIn("garbage-old-key", str(caught.exception))

    def test_apply_and_dry_run_together_rejected(self):
        with self._env():
            with self.assertRaises(CommandError):
                self._run("--apply", "--dry-run")


class RotateEmptyDatabaseTests(RotationFixtureMixin, TestCase):
    def test_all_rows_empty_is_successful_noop(self):
        self._device("allempty1", "")
        self._device("allempty2", "")
        with self._env():
            out = self._run("--apply")
        self.assertIn(
            "mode=apply total=2 already_new=0 rotated=0 legacy=0 "
            "corrupt=0 empty=2 failed=0",
            out,
        )

    def test_no_rows_is_successful_noop(self):
        out = StringIO()
        with mock.patch.dict(
            os.environ,
            {"TOTP_ROTATION_OLD_KEY": OLD_KEY, "TOTP_ROTATION_NEW_KEY": NEW_KEY},
        ):
            call_command("rotate_totp_encryption_key", "--apply", stdout=out)
        self.assertIn(
            "mode=apply total=0 already_new=0 rotated=0 legacy=0 "
            "corrupt=0 empty=0 failed=0",
            out.getvalue(),
        )


class RotateWriteFailureSentryTests(TestCase):
    def test_write_failure_event_carries_no_secret_locals(self):
        # task PR197-delta1: exc_info would ship _execute_plan frame locals
        # (expected_raw plaintext / token ciphertext) to Sentry.
        import sentry_sdk

        plaintext = "JBSWY3DPEHPK3PXPTOP-SECRET"
        token = "gAAAAABm-fake-ciphertext-token-value"
        events = []

        class CaptureTransport:
            def __call__(self, event):
                events.append(event)

            def flush(self, *args, **kwargs):
                pass

        def reset_sdk():
            sentry_sdk.get_client().close()
            sentry_sdk.init(dsn="")

        self.addCleanup(reset_sdk)
        self.assertTrue(
            init_sentry(
                dsn="http://public@example.invalid/1",
                environment="probe",
                transport=CaptureTransport(),
            )
        )
        records = []

        class CaptureHandler(logging.Handler):
            def emit(self, record):
                records.append(record)

        log = logging.getLogger(Command.__module__)
        handler = CaptureHandler(level=logging.ERROR)
        log.addHandler(handler)
        self.addCleanup(log.removeHandler, handler)

        def failing(self_, pk, expected_raw, new_token):
            raise RuntimeError("simulated write failure")

        counts = {"legacy": 1, "failed": 0}
        with mock.patch.object(Command, "_write_row", failing):
            Command()._execute_plan([(42, plaintext, token, "legacy")], counts)
        sentry_sdk.flush()
        self.assertEqual(counts, {"legacy": 0, "failed": 1})
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].levelno, logging.ERROR)
        self.assertIsNone(records[0].exc_info)
        message = records[0].getMessage()
        self.assertIn("id=42", message)
        self.assertIn("RuntimeError", message)
        blob = json.dumps(events)
        self.assertNotIn(plaintext, blob)
        self.assertNotIn(token, blob)
