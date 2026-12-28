"""SMTP, the notification outbox and public URLs."""

import os

from django.core.exceptions import ImproperlyConfigured

from .core import ALLOWED_HOSTS, DEBUG, DJANGO_ENV, THIS_MACHINE_HOSTS
from .env import _env_positive_int

EMAIL_BACKEND = os.getenv(
    "EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend"
)

EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "true").lower() == "true"

if not DEBUG:
    if DJANGO_ENV == "local" and set(ALLOWED_HOSTS) - THIS_MACHINE_HOSTS:
        raise ImproperlyConfigured(
            "DJANGO_ENV=local is only for a store reached on this machine, but "
            "DJANGO_ALLOWED_HOSTS names other hosts. For a deployment set "
            "DJANGO_ENV=production and remove the local trial lines from .env."
        )
    if DJANGO_ENV == "production" and EMAIL_BACKEND.endswith(".console.EmailBackend"):
        raise ImproperlyConfigured(
            "EMAIL_BACKEND is the console backend in production: no mail is sent "
            "and reset links are written to the logs. Remove EMAIL_BACKEND from "
            ".env and set the EMAIL_* SMTP keys."
        )

# Bounded: an inline send holds order row locks while it waits.
EMAIL_TIMEOUT = _env_positive_int("EMAIL_TIMEOUT", 10)

# Payloads hold one-time tokens, so rows are deleted on a clock.
NOTIFICATION_OUTBOX_TTL_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_TTL_SECONDS", 3 * 24 * 60 * 60
)

NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE = _env_positive_int(
    "NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE", 100
)

# Must exceed EMAIL_TIMEOUT or a second worker can start the same send.
NOTIFICATION_OUTBOX_LEASE_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_LEASE_SECONDS", 60
)

NOTIFICATION_OUTBOX_MAX_ATTEMPTS = _env_positive_int(
    "NOTIFICATION_OUTBOX_MAX_ATTEMPTS", 5
)

NOTIFICATION_OUTBOX_RETRY_BASE_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_RETRY_BASE_SECONDS", 30
)

NOTIFICATION_OUTBOX_RETRY_MAX_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_RETRY_MAX_SECONDS", 3600
)

NOTIFICATION_INTENT_MAX_ATTEMPTS = _env_positive_int(
    "NOTIFICATION_INTENT_MAX_ATTEMPTS", 5
)

DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER)
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000").rstrip("/")

# Set to the API origin when the storefront is served separately.
UNSUBSCRIBE_BASE_URL = (os.getenv("UNSUBSCRIBE_BASE_URL") or FRONTEND_URL).rstrip("/")
