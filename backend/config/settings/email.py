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

# A local-trial .env must not start as a deployment. Refused here, not by a
# system check: web and worker processes never run checks.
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

# The SMTP socket wait is bounded: an unset value means no timeout, and an
# inline send holds select_for_update row locks for the whole stall, blocking
# checkouts. 10s is several times a healthy handshake and still a bounded failure.
EMAIL_TIMEOUT = _env_positive_int("EMAIL_TIMEOUT", 10)

# Outbox payloads deliberately keep one-time token material the audit scrubber
# would drop, so deletion on a clock is the control: three days outlives any
# queue backlog and is bounded independently by PASSWORD_RESET_TIMEOUT.
NOTIFICATION_OUTBOX_TTL_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_TTL_SECONDS", 3 * 24 * 60 * 60
)

# The five drain knobs are all deployment properties; see .env.reference.
# Batch size bounds one pass (a ceiling; the pass stops early when idle).
NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE = _env_positive_int(
    "NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE", 100
)

# MUST exceed EMAIL_TIMEOUT or a second worker can start the same send, and
# should not exceed the drain interval by much.
NOTIFICATION_OUTBOX_LEASE_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_LEASE_SECONDS", 60
)

# Attempts per row before dead-lettering; the only thing that stops a
# permanently failing notification consuming the batch.
NOTIFICATION_OUTBOX_MAX_ATTEMPTS = _env_positive_int(
    "NOTIFICATION_OUTBOX_MAX_ATTEMPTS", 5
)

# base * 2**(attempt-1), capped: base is the first-failure wait and cap the
# longest wait a row ever sits through.
NOTIFICATION_OUTBOX_RETRY_BASE_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_RETRY_BASE_SECONDS", 30
)

NOTIFICATION_OUTBOX_RETRY_MAX_SECONDS = _env_positive_int(
    "NOTIFICATION_OUTBOX_RETRY_MAX_SECONDS", 3600
)

# PR194-delta1: replay attempts per durable intent before dead-lettering.
NOTIFICATION_INTENT_MAX_ATTEMPTS = _env_positive_int(
    "NOTIFICATION_INTENT_MAX_ATTEMPTS", 5
)

DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER)
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000").rstrip("/")
STOREFRONT_URL = (os.getenv("STOREFRONT_URL") or "").strip()

# Public API origin for signed email links that must land on the backend
# (restock unsubscribe, #241); defaults to FRONTEND_URL for single-origin
# deployments, set it to the API host when the storefront is served apart.
UNSUBSCRIBE_BASE_URL = (os.getenv("UNSUBSCRIBE_BASE_URL") or FRONTEND_URL).rstrip("/")
