"""``manage.py transition_totp_key_label [--apply]`` (#263, one-time).

The history rewrite renamed the derived TOTP key label from the pre-rewrite
value below to ``cartwright-store/totp-encryption-key/v1:``
(``config.settings._TOTP_KEY_LABEL``), so rows the old deployment encrypted
under the old derived key no longer decrypt. This command tries the NEW key
first, then the OLD-label derived key, and re-encrypts old-label (and legacy
plaintext) rows under the new key with per-row conditional UPDATEs. Dry-run
by default; --apply records one ``auth.totp_label_transitioned`` audit event.
Token-shaped rows neither key decrypts are corrupt: counted, logged by row
id, left untouched, and the run exits non-zero. Rerunning is a no-op.

The new key is the configured ``TOTP_ENCRYPTION_KEY``: in a derived-key
deployment that is exactly the derivation under the new label, and with an
explicit key configured it is that key. The old key is derived from
``SECRET_KEY`` under the old label, so this command covers derived-key
deployments whose ``SECRET_KEY`` is unchanged; explicit-key deployments
unaffected by the label use ``rotate_totp_encryption_key`` if their keys
differ.
"""

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from accounts.fields import _looks_like_fernet_token
from accounts.models import TOTPDevice
from common.fields import fernet_for_key
from common.models import AuditEvent

logger = logging.getLogger(__name__)

# TRANSITION-ONLY, marked for deletion: the pre-rewrite derivation label.
# Delete this constant (and this command) in a follow-up once the deploy
# transition in docs/runbook-incident-recovery.md section 3d is verified in
# production; after that no code may decrypt old-label rows. Never reuse it
# as a live label.
_OLD_LABEL = b"perfume-store/totp-encryption-key/v1:"

EVENT_TYPE = "auth.totp_label_transitioned"


def _try_decrypt(fernet, value):
    try:
        return fernet.decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError):
        return None


def _old_label_fernet(secret_key):
    digest = hashlib.sha256(_OLD_LABEL + secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest).decode("ascii"))


class Command(BaseCommand):
    help = (
        "One-time: re-encrypt TOTPDevice secrets written under the "
        "pre-rewrite key label under the configured TOTP_ENCRYPTION_KEY. "
        "Dry-run by default; --apply writes and audits."
    )

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write changes.")
        parser.add_argument(
            "--dry-run", action="store_true", help="Report only (the default)."
        )

    def _fernets(self):
        try:
            secret_key = settings.SECRET_KEY or ""
        except ImproperlyConfigured as exc:
            raise CommandError(
                "SECRET_KEY is empty; cannot derive the old-label TOTP key "
                "for the label transition."
            ) from exc
        if not secret_key:
            raise CommandError(
                "SECRET_KEY is empty; cannot derive the old-label TOTP key "
                "for the label transition."
            )
        try:
            new_fernet = fernet_for_key(getattr(settings, "TOTP_ENCRYPTION_KEY", ""))
        except ImproperlyConfigured as exc:
            raise CommandError(
                "TOTP_ENCRYPTION_KEY is not a valid Fernet key."
            ) from exc
        return _old_label_fernet(secret_key), new_fernet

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
            return "transitioned", plaintext
        if _looks_like_fernet_token(value):
            return "corrupt", None
        return "legacy", value

    def _summary(self, mode, total, counts):
        return (
            f"mode={mode} total={total} already_new={counts['already_new']} "
            f"transitioned={counts['transitioned']} legacy={counts['legacy']} "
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
                # No exc_info: a captured frame would carry secret material.
                logger.error(
                    "TOTPDevice id=%s label-transition write failed (%s).",
                    pk,
                    type(exc).__name__,
                )
                continue
            if not written:
                counts[kind] -= 1
                counts["failed"] += 1
                logger.warning(
                    "TOTPDevice id=%s changed during label transition; left untouched.",
                    pk,
                )

    def _plan(self, rows, old_fernet, new_fernet):
        counts = {
            "already_new": 0,
            "transitioned": 0,
            "legacy": 0,
            "corrupt": 0,
            "empty": 0,
            "failed": 0,
        }
        plan = []  # (pk, expected_raw, token, kind)
        for pk, value in rows:
            kind, plaintext = self._classify(old_fernet, new_fernet, value)
            counts[kind] += 1
            if kind in ("transitioned", "legacy"):
                token = new_fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")
                plan.append((pk, value, token, kind))
            elif kind == "corrupt":
                logger.warning(
                    "TOTPDevice id=%s holds a token neither the new nor the "
                    "old label key decrypts; left untouched.",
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
        # Zero-decryptable rail: rows exist but none usable under new/old/
        # legacy (e.g. wrong SECRET_KEY); abort before any write.
        usable = counts["already_new"] + counts["transitioned"] + counts["legacy"]
        nonempty = len(rows) - counts["empty"]
        if nonempty and usable == 0:
            self.stdout.write(summary)
            raise CommandError(
                "no row decrypts under the new or old label key and none "
                "is legacy plaintext; aborting before any write "
                "(wrong SECRET_KEY?)."
            )

        if apply:
            self._execute_plan(plan, counts)
            summary = self._summary(mode, len(rows), counts)
        self.stdout.write(summary)
        if apply:
            AuditEvent.record(
                EVENT_TYPE,
                detail={"mode": mode, "total": len(rows), **counts},
            )
        if counts["corrupt"] or counts["failed"]:
            raise CommandError(
                f"label transition incomplete: corrupt={counts['corrupt']} "
                f"failed={counts['failed']} (see log by row id; "
                "fix and rerun to resume)."
            )
