"""Issue #62: TOTP secrets encrypted at rest (raw-column assertions).
No literal key material: SECRET is the RFC 6238 public vector rebuilt from
its raw bytes; OTHER_KEY is generated at runtime (GitGuardian dummy-key FP).
"""

import base64
import importlib
from io import StringIO
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import TOTPDevice
from common import totp
from common.fields import FieldDecryptionError

SECRET = base64.b32encode(b"12345678901234567890").decode("ascii").rstrip("=")
OTHER_KEY = Fernet.generate_key().decode("ascii")  # runtime-generated, not a literal


def _raw_secret(pk):
    table = connection.ops.quote_name(TOTPDevice._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT secret FROM {table} WHERE id = %s", [pk])
        return cursor.fetchone()[0]


def _b32_decode_or_none(value):
    try:
        padding = "=" * ((8 - len(value) % 8) % 8)
        return base64.b32decode(value + padding, casefold=True)
    except Exception:
        return None


def _is_fernet_shaped(value):
    # Test-owned shape oracle (not the production helper): urlsafe-base64
    # decoding to a 0x80 version byte with >=73 bytes and (len-57)%16==0.
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii"))
    except (UnicodeError, ValueError):
        return False
    return len(raw) >= 73 and raw[0] == 0x80 and (len(raw) - 57) % 16 == 0


class TOTPEncryptionAtRestTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="encuser", password="x")
        self.device = TOTPDevice.objects.create(
            user=self.user,
            secret=SECRET,
            enabled=True,
            confirmed_at=timezone.now(),
        )

    def test_raw_column_never_holds_plaintext(self):
        raw = _raw_secret(self.device.pk)
        self.assertNotEqual(raw, SECRET)
        self.assertNotIn(SECRET, raw)
        decoded = _b32_decode_or_none(raw)
        self.assertNotEqual(decoded, _b32_decode_or_none(SECRET))

    def test_round_trip_and_verify_still_work(self):
        fetched = TOTPDevice.objects.get(pk=self.device.pk)
        self.assertEqual(fetched.secret, SECRET)
        code = totp.totp(SECRET, 59)
        self.assertIsNotNone(
            totp.verify_code(fetched.secret, code, 59, last_used_counter=None)
        )
        # Wrong code still rejected.
        wrong = "000000" if code != "000000" else "111111"
        self.assertIsNone(totp.verify_code(fetched.secret, wrong, 59))

    def test_queryset_update_encrypts(self):
        new_secret = totp.generate_secret()
        TOTPDevice.objects.filter(pk=self.device.pk).update(secret=new_secret)
        raw = _raw_secret(self.device.pk)
        self.assertNotEqual(raw, new_secret)
        self.assertEqual(TOTPDevice.objects.get(pk=self.device.pk).secret, new_secret)

    def test_wrong_key_read_raises_typed_error_not_plaintext(self):
        with override_settings(TOTP_ENCRYPTION_KEY=OTHER_KEY):
            with self.assertRaises(FieldDecryptionError):
                TOTPDevice.objects.get(pk=self.device.pk)

    def test_migration_aborts_on_token_from_a_different_key(self):
        # A row already encrypted under another key (partial migration +
        # key rotation) must abort the backfill loudly, not be treated as
        # plaintext and double-encrypted into corruption.
        migration = importlib.import_module(
            "accounts.migrations.0004_totpdevice_secret_encrypted"
        )
        from django.apps import apps as django_apps

        other_token = (
            Fernet(OTHER_KEY.encode("ascii")).encrypt(SECRET.encode()).decode()
        )
        # self.device (earlier pk) stays plaintext; a later row holds the
        # other-key token. Pre-scan must abort before encrypting anything.
        other_user = User.objects.create_user(username="otherkey", password="x")
        other_device = TOTPDevice.objects.create(
            user=other_user,
            secret=SECRET,
            enabled=True,
            confirmed_at=timezone.now(),
        )
        table = connection.ops.quote_name(TOTPDevice._meta.db_table)
        with connection.cursor() as cursor:
            # Raw plaintext for the earlier row (ORM create encrypted it).
            cursor.execute(
                f"UPDATE {table} SET secret = %s WHERE id = %s",
                [SECRET, self.device.pk],
            )
            cursor.execute(
                f"UPDATE {table} SET secret = %s WHERE id = %s",
                [other_token, other_device.pk],
            )
        self.assertEqual(_raw_secret(other_device.pk), other_token)
        self.assertEqual(_raw_secret(self.device.pk), SECRET)

        editor = connection.schema_editor()
        with self.assertRaises(RuntimeError) as caught:
            migration.encrypt_existing_secrets(django_apps, editor)
        self.assertIn("different", str(caught.exception))
        # Nothing modified: token row not double-encrypted, and the earlier
        # plaintext row was not encrypted before the abort either.
        self.assertEqual(_raw_secret(other_device.pk), other_token)
        self.assertEqual(_raw_secret(self.device.pk), SECRET)

    def _write_raw(self, pk, value):
        table = connection.ops.quote_name(TOTPDevice._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(f"UPDATE {table} SET secret = %s WHERE id = %s", [value, pk])

    def test_legacy_plaintext_row_readable_and_verifies(self):
        # Old-backend writer in the release window (migrations first).
        self._write_raw(self.device.pk, SECRET)
        fetched = TOTPDevice.objects.get(pk=self.device.pk)
        self.assertEqual(fetched.secret, SECRET)
        code = totp.totp(SECRET, 59)
        self.assertIsNotNone(totp.verify_code(fetched.secret, code, 59))
        wrong = "000000" if code != "000000" else "111111"
        self.assertIsNone(totp.verify_code(fetched.secret, wrong, 59))

    def test_legacy_row_encrypted_on_next_save(self):
        self._write_raw(self.device.pk, SECRET)
        fetched = TOTPDevice.objects.get(pk=self.device.pk)
        fetched.last_used_counter = 1
        fetched.save()
        raw = _raw_secret(self.device.pk)
        self.assertNotEqual(raw, SECRET)
        self.assertEqual(TOTPDevice.objects.get(pk=self.device.pk).secret, SECRET)

    def test_backfill_command_encrypts_legacy_rows(self):
        self._write_raw(self.device.pk, SECRET)
        call_command("backfill_totp_encryption", stdout=StringIO())
        raw = _raw_secret(self.device.pk)
        self.assertNotEqual(raw, SECRET)
        self.assertEqual(TOTPDevice.objects.get(pk=self.device.pk).secret, SECRET)

    def test_backfill_sweep_leaves_zero_plaintext_and_is_idempotent(self):
        # #122 S1/C2 dump-level proof: a production-shaped copy is a mixed
        # estate - one row already Fernet-encrypted by current code, two
        # legacy plaintext rows as a restored/old-writer DB holds them (raw
        # SQL bypasses ORM encryption). A dump carries exactly these raw
        # column bytes, so sweeping the raw column sweeps the dump. After
        # the release-path backfill: 0 plaintext-shaped rows, every row
        # decrypts to its original secret, and a rerun leaves every raw
        # value byte-identical (idempotent, as in a re-run release).
        originals = {self.device.pk: SECRET}
        for username in ("sweep2", "sweep3"):
            secret = totp.generate_secret()
            device = TOTPDevice.objects.create(
                user=User.objects.create_user(username=username, password="x"),
                secret=secret,
                enabled=True,
                confirmed_at=timezone.now(),
            )
            originals[device.pk] = secret
            self._write_raw(device.pk, secret)
        self.assertEqual(len(set(originals.values())), 3)

        def sweep():
            table = connection.ops.quote_name(TOTPDevice._meta.db_table)
            with connection.cursor() as cursor:
                cursor.execute(f"SELECT id, secret FROM {table} ORDER BY id")
                return dict(cursor.fetchall())

        # Precondition: the sweep can see the legacy estate (2 plaintext, 1 token).
        before = sweep()
        self.assertEqual(set(before), set(originals))
        self.assertEqual(sum(raw == originals[pk] for pk, raw in before.items()), 2)
        self.assertEqual(sum(_is_fernet_shaped(raw) for raw in before.values()), 1)

        call_command("backfill_totp_encryption", stdout=StringIO())

        after = sweep()
        self.assertEqual(set(after), set(originals))
        plaintext_after = [
            pk
            for pk, raw in after.items()
            if raw == originals[pk] or not _is_fernet_shaped(raw)
        ]
        self.assertEqual(plaintext_after, [])
        self.assertEqual(after[self.device.pk], before[self.device.pk])
        for pk, raw in after.items():
            with self.subTest(pk=pk):
                self.assertNotIn(originals[pk], raw)
                self.assertEqual(TOTPDevice.objects.get(pk=pk).secret, originals[pk])

        call_command("backfill_totp_encryption", stdout=StringIO())
        self.assertEqual(sweep(), after)

    def test_backfill_does_not_overwrite_concurrent_reenrollment(self):
        # Interleave: after the snapshot, a live re-enrollment writes a new
        # secret (encrypted, via ORM) before backfill's update for that row.
        migration = importlib.import_module(
            "accounts.migrations.0004_totpdevice_secret_encrypted"
        )
        from django.apps import apps as django_apps

        new_secret = totp.generate_secret()
        other_user = User.objects.create_user(username="raceother", password="x")
        other = TOTPDevice.objects.create(
            user=other_user,
            secret=totp.generate_secret(),
            enabled=True,
            confirmed_at=timezone.now(),
        )
        other_secret = TOTPDevice.objects.get(pk=other.pk).secret
        self._write_raw(self.device.pk, SECRET)  # device = legacy row, snapshot
        self._write_raw(other.pk, other_secret)  # other = legacy row too
        # Current device is the racy one; re-enroll it mid-backfill.
        original = migration._update_if_unchanged
        rotated = []

        def racy_update(cursor, table, pk, expected, new_value):
            if pk == self.device.pk and not rotated:
                rotated.append(pk)
                # Live writer between snapshot and update (new code encrypts).
                TOTPDevice.objects.filter(pk=pk).update(secret=new_secret)
            return original(cursor, table, pk, expected, new_value)

        with mock.patch.object(migration, "_update_if_unchanged", racy_update):
            migration.encrypt_existing_secrets(django_apps, connection.schema_editor())
        self.assertEqual(rotated, [self.device.pk])
        # New secret preserved (and was written encrypted by the live writer).
        self.assertNotEqual(_raw_secret(self.device.pk), new_secret)
        self.assertEqual(TOTPDevice.objects.get(pk=self.device.pk).secret, new_secret)
        # Untouched other row was still backfilled normally.
        self.assertNotEqual(_raw_secret(other.pk), other_secret)
        self.assertEqual(TOTPDevice.objects.get(pk=other.pk).secret, other_secret)

    def test_empty_key_refuses_write_loudly(self):
        with override_settings(TOTP_ENCRYPTION_KEY=""):
            with self.assertRaises(ImproperlyConfigured):
                TOTPDevice.objects.create(
                    user=User.objects.create_user(username="nokey", password="x"),
                    secret=SECRET,
                    enabled=True,
                    confirmed_at=timezone.now(),
                )


@override_settings(DEBUG=True)
class TOTPCodeGuardTests(TestCase):
    def test_refuses_outside_dev_environments(self):
        user = User.objects.create_user(username="alice62", password="x")
        TOTPDevice.objects.create(
            user=user, secret=SECRET, enabled=True, confirmed_at=timezone.now()
        )
        with override_settings(DEBUG=False):
            with self.assertRaises(CommandError):
                call_command("totp_code", "alice62", stdout=StringIO())

    def test_allows_in_dev_environment(self):
        user = User.objects.create_user(username="bob62", password="x")
        TOTPDevice.objects.create(
            user=user, secret=SECRET, enabled=True, confirmed_at=timezone.now()
        )
        out = StringIO()
        with mock.patch.object(totp, "now", return_value=59):
            call_command("totp_code", "bob62", stdout=out)
        self.assertIn("code: 287082", out.getvalue())
