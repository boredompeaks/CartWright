"""TOTP-secret field: tolerant legacy read, strict otherwise.

Narrow subclass (not common.EncryptedCharField) because only this field has
a release-window legacy: migrations run before old-backend replacement, so
an old writer can still write plaintext after 0004. Other fields keep the
common field's strict refuse-everything-undecryptable semantics.
"""

import base64

from common.fields import EncryptedCharField


def _looks_like_fernet_token(value):
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii"))
    except (UnicodeError, ValueError):
        return False
    if len(raw) < 73 or raw[0] != 0x80 or (len(raw) - 57) % 16 != 0:
        return False
    return base64.urlsafe_b64encode(raw).decode("ascii") == value or (
        value.startswith("gAAAAA") and len(value) >= 80
    )


class LegacyTolerantEncryptedCharField(EncryptedCharField):
    """EncryptedCharField that reads legacy plaintext rows as-is.

    Token-shaped-but-undecryptable values still raise FieldDecryptionError
    via the parent; the next save re-encrypts a legacy value (writes always
    go through get_prep_value).
    """

    def from_db_value(self, value, expression, connection):
        if value and not _looks_like_fernet_token(value):
            return value  # legacy plaintext from the old-writer window
        return super().from_db_value(value, expression, connection)
