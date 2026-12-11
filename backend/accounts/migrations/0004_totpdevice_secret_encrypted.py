"""Encrypt TOTPDevice.secret at rest (#62): widen column, encrypt rows (raw SQL).
Idempotent for rows decrypting under the configured key; a token-shaped value
that does not decrypt (different key) aborts before any row is modified.
Reverse decrypts to plaintext before shrinking -- rollback re-exposes plaintext.
"""

import base64

from cryptography.fernet import InvalidToken
from django.db import migrations, models

from accounts.fields import LegacyTolerantEncryptedCharField
from common.fields import get_fernet


def _try_decrypt(fernet, value):
    try:
        return fernet.decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError):
        return None


def _looks_like_fernet_token(value):
    """Structural Fernet-token check, independent of any key.

    A Fernet token urlsafe-base64-decodes to: 1 version byte (0x80) +
    8 timestamp + 16 IV + N*16 AES-CBC ciphertext + 32 HMAC-SHA256, i.e.
    at least 73 bytes with ``(len - 57) % 16 == 0``. Genuine tokens also
    carry the ``gAAAAA`` base64 prefix for current-era timestamps.
    """
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii"))
    except (UnicodeError, ValueError):
        return False
    if len(raw) < 73 or raw[0] != 0x80 or (len(raw) - 57) % 16 != 0:
        return False
    # Canonical base64 round-trip, or the well-known token prefix.
    if base64.urlsafe_b64encode(raw).decode("ascii") == value:
        return True
    return value.startswith("gAAAAA") and len(value) >= 80


def _raw_rows(apps, schema_editor):
    # Raw SQL, not the historical model: during reversal the model state at
    # this operation may still carry the encrypted field, whose ORM read
    # would silently decrypt (and whose update would re-encrypt). The column
    # bytes are the subject here.
    device_model = apps.get_model("accounts", "TOTPDevice")
    table = schema_editor.connection.ops.quote_name(device_model._meta.db_table)
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f"SELECT id, secret FROM {table}")
        return table, cursor.fetchall()


def _update_if_unchanged(cursor, table, pk, expected_raw, new_value):
    # Conditional on the snapshot value: rowcount 0 means the row changed
    # under us (e.g. concurrent re-enrollment) -- skip, never overwrite.
    cursor.execute(
        f"UPDATE {table} SET secret = %s WHERE id = %s AND secret = %s",
        [new_value, pk, expected_raw],
    )
    return cursor.rowcount > 0


def encrypt_existing_secrets(apps, schema_editor):
    fernet = get_fernet()
    table, rows = _raw_rows(apps, schema_editor)
    # Pre-scan before writing anything: a token-shaped value that does not
    # decrypt under the current key was encrypted under a different key.
    # Encrypting it as if it were plaintext would corrupt it irreversibly,
    # so abort the whole migration (its transaction rolls back too).
    for pk, value in rows:
        if (
            value
            and _try_decrypt(fernet, value) is None
            and _looks_like_fernet_token(value)
        ):
            raise RuntimeError(
                f"accounts 0004 aborted: TOTPDevice id={pk} holds a Fernet "
                "token that does not decrypt under the configured "
                "TOTP_ENCRYPTION_KEY (encrypted under a different key). "
                "No rows were modified. Restore the key the rows were "
                "written with, or decrypt them under that key first, then "
                "re-run this migration; never re-encrypt a token as "
                "plaintext."
            )
    with schema_editor.connection.cursor() as cursor:
        for pk, value in rows:
            if not value or _try_decrypt(fernet, value) is not None:
                continue
            token = fernet.encrypt(value.encode("utf-8")).decode("ascii")
            _update_if_unchanged(cursor, table, pk, value, token)


def decrypt_existing_secrets(apps, schema_editor):
    fernet = get_fernet()
    table, rows = _raw_rows(apps, schema_editor)
    with schema_editor.connection.cursor() as cursor:
        for pk, value in rows:
            if not value:
                continue
            plaintext = _try_decrypt(fernet, value)
            if plaintext is None:
                continue
            _update_if_unchanged(cursor, table, pk, value, plaintext)


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0003_address"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(
                    model_name="totpdevice",
                    name="secret",
                    field=models.CharField(max_length=255),
                ),
            ],
            database_operations=[
                migrations.AlterField(
                    model_name="totpdevice",
                    name="secret",
                    field=models.CharField(max_length=255),
                ),
            ],
        ),
        migrations.RunPython(
            encrypt_existing_secrets,
            decrypt_existing_secrets,
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(
                    model_name="totpdevice",
                    name="secret",
                    field=LegacyTolerantEncryptedCharField(max_length=255),
                ),
            ],
            database_operations=[],
        ),
    ]
