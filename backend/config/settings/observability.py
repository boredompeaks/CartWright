"""Alert thresholds, logging and error tracking."""

import logging
import os

# common.sentry is stdlib-only at module scope; the SDK import stays inside
# init_sentry, so an unconfigured process never loads it.
from common.sentry import init_sentry

from .core import DJANGO_ENV
from .env import _env_float, _env_int, settings_logger_name

# Comma-separated admin mailboxes; empty disables alerts.
ALERT_RECIPIENTS = os.getenv("ALERT_RECIPIENTS", "")

# Alert when the last recorded backup_db success is older than this; 0 disables.
BACKUP_ALERT_MAX_AGE_HOURS = _env_int("BACKUP_ALERT_MAX_AGE_HOURS", 26)

# Per-type dedupe window for the pollable /health/ and dashboard triggers.
ALERT_COOLDOWN_SECONDS = _env_int("ALERT_COOLDOWN_SECONDS", 300)

# At least this many failed payments in the trailing window fires the spike
# alert (defaults: 3 in 300).
PAYMENT_FAILURE_SPIKE_COUNT = _env_int("PAYMENT_FAILURE_SPIKE_COUNT", 3)

PAYMENT_FAILURE_SPIKE_WINDOW_SECONDS = _env_int(
    "PAYMENT_FAILURE_SPIKE_WINDOW_SECONDS", 300
)

# Env-driven dictConfig baseline: only console and an optional rotating file, so
# an unconfigured deployment cannot reach the network from logging.

# NOTSET is absent: a root logger at NOTSET logs everything.
_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _env_log_level(name, default):
    """Resolve a log level; an unknown value falls back with a warning instead
    of failing the import."""
    raw = os.getenv(name, "").strip().upper()
    if raw in _VALID_LOG_LEVELS:
        return raw
    if raw:
        logging.getLogger(settings_logger_name).warning(
            "Ignoring unsupported %s value %r; using %s", name, raw, default
        )
    return default


def _build_logging(app_level, file_path=None):
    """Return the LOGGING dict.

    Console is always wired; a rotating file joins only when LOG_FILE names a
    path, because no hardcoded path may assume a writable location.
    """
    handlers = {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "plain",
        },
    }
    root_handlers = ["console"]
    if file_path:
        handlers["file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "formatter": "plain",
            "filename": file_path,
            "maxBytes": 5 * 1024 * 1024,
            "backupCount": 3,
        }
        root_handlers.append("file")
    return {
        "version": 1,
        # Loggers created before settings import keep working.
        "disable_existing_loggers": False,
        "formatters": {
            # Brace-style: audit details render dicts, which %-style templates
            # collide with. The correlation id is stamped by the formatter
            # itself, so a new call site cannot forget it.
            "plain": {
                "()": "common.middleware.RequestIDFormatter",
                "format": (
                    "{levelname} {asctime} {name} request_id={request_id} {message}"
                ),
                "style": "{",
            },
        },
        "handlers": handlers,
        "root": {"handlers": root_handlers, "level": app_level},
        "loggers": {
            "django.request": {"level": "ERROR"},
            # Pinned at INFO so AuditEvent.record lines survive a raised LOG_LEVEL.
            "common.audit": {"level": "INFO"},
        },
    }


APP_LOG_LEVEL = _env_log_level("LOG_LEVEL", "INFO")
LOGGING = _build_logging(APP_LOG_LEVEL, os.getenv("LOG_FILE"))

# Error tracking is optional and env-gated: with no SENTRY_DSN nothing is
# imported or initialised. The DSN lives in the environment, never the repo.


# The declared deployment environment is the default label, so a staging error
# can never be filed as production.
SENTRY_DSN = (os.getenv("SENTRY_DSN") or "").strip()

SENTRY_ENVIRONMENT = (os.getenv("SENTRY_ENVIRONMENT") or "").strip() or DJANGO_ENV

# 1.0 ships every event; lower it to bound spend during volume.
SENTRY_SAMPLE_RATE = _env_float("SENTRY_SAMPLE_RATE", 1.0)

# Tracing is off: this app instruments no transactions.
SENTRY_TRACES_SAMPLE_RATE = _env_float("SENTRY_TRACES_SAMPLE_RATE", 0.0)

# The deploy SHA labels a release; either name is accepted because the two CI
# systems export different ones, and neither defaults (a guess is worse).
SENTRY_RELEASE = (
    (os.getenv("RELEASE_SHA") or "").strip()
    or (os.getenv("GIT_SHA") or "").strip()
    or None
)


def _init_error_tracking(
    dsn,
    environment,
    sample_rate,
    traces_sample_rate,
    *,
    release=None,
):
    """Initialise the denylist-guarded tracker; inert without a DSN.

    The implementation lives in common.sentry, imported at module scope above:
    its module scope is stdlib-only and the SDK import stays inside
    init_sentry, so an unconfigured process never loads the SDK. Its logger is
    passed through so a refused DSN or missing package warns from
    config.settings.
    """
    return init_sentry(
        dsn=dsn,
        environment=environment,
        release=release,
        sample_rate=sample_rate,
        traces_sample_rate=traces_sample_rate,
        log=logging.getLogger(settings_logger_name),
    )


ERROR_TRACKING_ENABLED = _init_error_tracking(
    SENTRY_DSN,
    SENTRY_ENVIRONMENT,
    SENTRY_SAMPLE_RATE,
    SENTRY_TRACES_SAMPLE_RATE,
    release=SENTRY_RELEASE,
)
