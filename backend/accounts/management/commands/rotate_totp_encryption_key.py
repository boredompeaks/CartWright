"""``manage.py rotate_totp_encryption_key [--apply]`` (#62 partial).
Env-only keys (TOTP_ROTATION_OLD_KEY/NEW_KEY), never logged. Dry-run default;
--apply writes per-row conditional UPDATEs (resumable mixed-key state).
New-key decrypt skips, old-key decrypt rotates, non-token legacy encrypts,
token-shaped undecryptable is corrupt (counted, untouched, exit non-zero).
"""

import logging
import os

from cryptography.fernet import InvalidToken
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from accounts.fields import _looks_like_fernet_token
from accounts.models import TOTPDevice
from common.fields import fernet_for_key

logger = logging.getLogger(__name__)

OLD_ENV = "TOTP_ROTATION_OLD_KEY"
NEW_ENV = "TOTP_ROTATION_NEW_KEY"


def _try_decrypt(fernet, value):
    try:
        return fernet.decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError):
        return None


class Command(BaseCommand):
    help = (
        "Re-encrypt TOTPDevice secrets from TOTP_ROTATION_OLD_KEY to "
        "TOTP_ROTATION_NEW_KEY (env only). Dry-run by default; --apply writes."
    )

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write changes.")
        parser.add_argument(
            "--dry-run", action="store_true", help="Report only (the default)."
        )

    def _fernets(self):
        old_key = os.environ.get(OLD_ENV, "")
        new_key = os.environ.get(NEW_ENV, "")
        if not old_key or not new_key:
            raise CommandError(
                f"{OLD_ENV} and {NEW_ENV} must both be set in the environment."
            )
        try:
            old_fernet, new_fernet = fernet_for_key(old_key), fernet_for_key(new_key)
        except ImproperlyConfigured as exc:
            raise CommandError("a rotation key is not a valid Fernet key.") from exc
        # Same key bytes under a different encoding (e.g. standard vs urlsafe
        # base64) must also be refused: probe-decrypt instead of comparing strings.
        probe = old_fernet.encrypt(b"rotation-probe").decode("ascii")
        if _try_decrypt(new_fernet, probe) is not None:
            raise CommandError("old and new rotation keys must differ.")
        return old_fernet, new_fernet

    def _rows(self):
        table = connection.ops.quote_name(TOTPDevice._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT id, secret FROM {table} ORDER BY id")
            return cursor.fetchall()

    def _write_row(self, pk, expected_raw, token):
        # Conditional on the scanned value: rowcount 0 = row changed under us.
        table = connection.ops.quote_name(TOTPDevice._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE {table} SET secret = %s WHERE id = %s AND secret = %s",
                [token, pk, expected_raw],
            )
            return cursor.rowcount > 0

    def _classify(self, old_fernet, new_fernet, value):
        if not value:
            return "empty", None
        if _try_decrypt(new_fernet, value) is not None:
            return "already_new", None
        plaintext = _try_decrypt(old_fernet, value)
        if plaintext is not None:
            return "rotated", plaintext
        if _looks_like_fernet_token(value):
            return "corrupt", None
        return "legacy", value

    def _summary(self, mode, total, counts):
        return (
            f"mode={mode} total={total} already_new={counts['already_new']} "
            f"rotated={counts['rotated']} legacy={counts['legacy']} "
            f"corrupt={counts['corrupt']} empty={counts['empty']} "
            f"failed={counts['failed']}"
        )

    def _execute_plan(self, plan, counts):
        for pk, expected_raw, token, kind in plan:
            try:
                written = self._write_row(pk, expected_raw, token)
            except Exception as exc:
                counts[kind] -= 1
                counts["failed"] += 1
                # task PR197-delta1: no exc_info — Sentry would capture frame
                # locals (plaintext/ciphertext secret material). Type+pk only.
                logger.error(
                    "TOTPDevice id=%s rotation write failed (%s).",
                    pk,
                    type(exc).__name__,
                )
                continue
            if not written:
                counts[kind] -= 1
                counts["failed"] += 1
                logger.warning(
                    "TOTPDevice id=%s changed during rotation; left untouched.", pk
                )

    def _plan(self, rows, old_fernet, new_fernet):
        counts = {
            "already_new": 0,
            "rotated": 0,
            "legacy": 0,
            "corrupt": 0,
            "empty": 0,
            "failed": 0,
        }
        plan = []  # (pk, expected_raw, token, kind)
        for pk, value in rows:
            kind, plaintext = self._classify(old_fernet, new_fernet, value)
            counts[kind] += 1
            if kind in ("rotated", "legacy"):
                token = new_fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")
                plan.append((pk, value, token, kind))
            elif kind == "corrupt":
                logger.warning(
                    "TOTPDevice id=%s holds an undecryptable token; left untouched.",
                    pk,
                )
        return counts, plan

    def handle(self, *args, **options):
        if options["apply"] and options["dry_run"]:
            raise CommandError("--apply and --dry-run are mutually exclusive.")
        apply = options["apply"]
        old_fernet, new_fernet = self._fernets()
        rows = self._rows()
        counts, plan = self._plan(rows, old_fernet, new_fernet)

        mode = "apply" if apply else "dry-run"
        summary = self._summary(mode, len(rows), counts)
        # Zero-decryptable rail: rows exist but none usable under old/new/legacy.
        usable = counts["already_new"] + counts["rotated"] + counts["legacy"]
        nonempty = len(rows) - counts["empty"]
        if nonempty and usable == 0:
            self.stdout.write(summary)
            raise CommandError(
                "no row decrypts under old or new key and none is legacy "
                "plaintext; aborting before any write (wrong old key?)."
            )

        if apply:
            self._execute_plan(plan, counts)
            summary = self._summary(mode, len(rows), counts)
        self.stdout.write(summary)
        if counts["corrupt"] or counts["failed"]:
            raise CommandError(
                f"rotation incomplete: corrupt={counts['corrupt']} "
                f"failed={counts['failed']} (see log by row id; rerun to resume)."
            )
