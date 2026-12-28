"""The at-rest encryption key and the published-secret check.

Imported last so a boot missing several values still names the older guards first."""

import base64
import hashlib
import logging
import os

from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured

from .accounts import ACCOUNT_CHALLENGE_SECRET
from .core import _WEAK_SECRETS_ALLOWED, DEBUG, SECRET_KEY, _is_published
from .env import SETTINGS_LOGGER, _is_test_run
from .payments import RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET
from .shipping import DELHIVERY_WEBHOOK_TOKEN, SHIPROCKET_WEBHOOK_TOKEN

_TOTP_KEY_LABEL = b"cartwright-store/totp-encryption-key/v1:"


def _derive_development_totp_key(secret_key):
    """A stable Fernet key from SECRET_KEY, for development and tests only."""
    if not secret_key:
        raise ImproperlyConfigured(
            "SECRET_KEY is empty, so a development TOTP encryption key cannot "
            "be derived; set DJANGO_SECRET_KEY or TOTP_ENCRYPTION_KEY."
        )
    digest = hashlib.sha256(_TOTP_KEY_LABEL + secret_key.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii")


def _totp_encryption_key(raw, secret_key, debug, test_run):
    """A valid Fernet key; required when DEBUG is off outside tests."""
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
    logging.getLogger(SETTINGS_LOGGER).warning(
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

if (
    not _WEAK_SECRETS_ALLOWED
    and len(set(base64.urlsafe_b64decode(TOTP_ENCRYPTION_KEY))) < 5
):
    raise ImproperlyConfigured(
        "TOTP_ENCRYPTION_KEY is a placeholder. Set a unique key, for example "
        "the output of: openssl rand -base64 32 | tr '+/' '-_'"
    )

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
