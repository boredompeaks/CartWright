"""The at-rest encryption key and the published-secret check.

Imported after the other guards, so a boot missing several values names them first."""

import base64
import hashlib
import logging
import os

from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured

from .accounts import ACCOUNT_CHALLENGE_SECRET
from .carriers import DELHIVERY_WEBHOOK_TOKEN, SHIPROCKET_WEBHOOK_TOKEN
from .core import _WEAK_SECRETS_ALLOWED, DEBUG, SECRET_KEY, _is_published
from .env import _is_test_run, settings_logger_name
from .payments import RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET

# PRISTINE-13d2a (#52 P0 prerequisite): the key that encrypts secrets at rest
# (common.fields.EncryptedCharField; the first consumer is the TOTP device
# secret). Fernet wants exactly 32 random bytes in urlsafe base64, so an
# explicit value is validated HERE: a typo'd key must fail the boot, not the
# first staff login. With no key, development (DEBUG, or the test runner's
# argv) derives one deterministically from SECRET_KEY so a row written before
# a restart still decrypts, and every other boot is REFUSED - a missing key
# that silently downgraded the column to plaintext is the defect this avoids.
#
# Deliberately resolved AFTER the other SPEC-22-03 boot guards: a boot that is
# missing two keys must still name the one the operator was already looking
# at, and the deployment-contract pins assert that by name.
_TOTP_KEY_LABEL = b"cartwright-store/totp-encryption-key/v1:"


def _derive_development_totp_key(secret_key):
    """The deterministic development Fernet key, derived from SECRET_KEY.

    Deterministic on purpose: a test database or a long-lived dev database
    keeps rows written before this process started, and a random per-process
    key would make every one of them undecryptable. Derived rather than
    written down so no usable key exists in the repository; it is still only
    a development convenience, which is why the resolver admits it only where
    DEBUG or a test run already permits an unconfigured secret.
    """
    if not secret_key:
        raise ImproperlyConfigured(
            "SECRET_KEY is empty, so a development TOTP encryption key cannot "
            "be derived; set DJANGO_SECRET_KEY or TOTP_ENCRYPTION_KEY."
        )
    digest = hashlib.sha256(_TOTP_KEY_LABEL + secret_key.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii")


def _totp_encryption_key(raw, secret_key, debug, test_run):
    """Resolve TOTP_ENCRYPTION_KEY, refusing a boot that cannot encrypt.

    A supplied key is shape-checked (Fernet, not merely "non-empty") because a
    malformed key accepted at boot would fail on the first encrypted write.
    Without one, DEBUG and the test runner get the derived development key and
    ONE warning; every other environment is refused by name. The refusal is
    the point: the field raises on a missing key at use time anyway, and this
    moves that failure to the boot where an operator can see it.
    """
    key = (raw or "").strip()
    if key:
        try:
            Fernet(key)
        except ValueError as exc:
            raise ImproperlyConfigured(
                "TOTP_ENCRYPTION_KEY is not a Fernet key: it must be exactly "
                "32 random bytes, urlsafe-base64 encoded (44 characters). "
                'Generate one with: python -c "from cryptography.fernet '
                'import Fernet; print(Fernet.generate_key().decode())"'
            ) from exc
        return key
    if not (debug or test_run):
        raise ImproperlyConfigured(
            "TOTP_ENCRYPTION_KEY must be set when DJANGO_DEBUG is false: "
            "without it TOTP secrets could only be stored in plaintext, and "
            "booting with encryption silently off is the defect this refuses. "
            "Set a Fernet key (see backend/.env.example)."
        )
    logging.getLogger(settings_logger_name).warning(
        "TOTP_ENCRYPTION_KEY is unset; deriving a development key from "
        "DJANGO_SECRET_KEY. Rows written this way cannot be read by a "
        "deployment with a different SECRET_KEY or a real TOTP_ENCRYPTION_KEY."
    )
    return _derive_development_totp_key(secret_key)


TOTP_ENCRYPTION_KEY = _totp_encryption_key(
    os.getenv("TOTP_ENCRYPTION_KEY"),
    SECRET_KEY,
    DEBUG,
    _is_test_run(),
)

# A key of near-identical bytes is a placeholder, never 32 random ones.
if (
    not _WEAK_SECRETS_ALLOWED
    and len(set(base64.urlsafe_b64decode(TOTP_ENCRYPTION_KEY))) < 5
):
    raise ImproperlyConfigured(
        "TOTP_ENCRYPTION_KEY is a placeholder. Set a unique key, for example "
        "the output of: openssl rand -base64 32 | tr '+/' '-_'"
    )

# Blank means "not configured" and stays allowed.
if not _WEAK_SECRETS_ALLOWED:
    for _name, _value in (
        ("RAZORPAY_KEY_ID", RAZORPAY_KEY_ID),
        ("RAZORPAY_KEY_SECRET", RAZORPAY_KEY_SECRET),
        ("RAZORPAY_WEBHOOK_SECRET", RAZORPAY_WEBHOOK_SECRET),
        ("SHIPROCKET_WEBHOOK_TOKEN", SHIPROCKET_WEBHOOK_TOKEN),
        ("DELHIVERY_WEBHOOK_TOKEN", DELHIVERY_WEBHOOK_TOKEN),
        ("ACCOUNT_CHALLENGE_SECRET", ACCOUNT_CHALLENGE_SECRET),
    ):
        if _is_published(_value or ""):
            raise ImproperlyConfigured(
                f"{_name} is an example or test value published in this "
                "repository. Set your own, or leave it empty."
            )
