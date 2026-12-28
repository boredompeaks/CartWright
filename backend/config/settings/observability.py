"""Alert thresholds, logging and error tracking."""

import logging
import os

from common.sentry import init_sentry

from .core import DJANGO_ENV
from .env import SETTINGS_LOGGER, _env_float, _env_int

ALERT_RECIPIENTS = os.getenv("ALERT_RECIPIENTS", "")
BACKUP_ALERT_MAX_AGE_HOURS = _env_int("BACKUP_ALERT_MAX_AGE_HOURS", 26)
ALERT_COOLDOWN_SECONDS = _env_int("ALERT_COOLDOWN_SECONDS", 300)
PAYMENT_FAILURE_SPIKE_COUNT = _env_int("PAYMENT_FAILURE_SPIKE_COUNT", 3)

PAYMENT_FAILURE_SPIKE_WINDOW_SECONDS = _env_int(
    "PAYMENT_FAILURE_SPIKE_WINDOW_SECONDS", 300
)

_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _env_log_level(name, default):
    """A known level, or the default with a warning."""
    raw = os.getenv(name, "").strip().upper()
    if raw in _VALID_LOG_LEVELS:
        return raw
    if raw:
        logging.getLogger(SETTINGS_LOGGER).warning(
            "Ignoring unsupported %s value %r; using %s", name, raw, default
        )
    return default


def _build_logging(app_level, file_path=None):
    """Console logging, plus a rotating file when LOG_FILE is set."""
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
        "disable_existing_loggers": False,
        "formatters": {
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
            "common.audit": {"level": "INFO"},
        },
    }


APP_LOG_LEVEL = _env_log_level("LOG_LEVEL", "INFO")
LOGGING = _build_logging(APP_LOG_LEVEL, os.getenv("LOG_FILE"))
SENTRY_DSN = (os.getenv("SENTRY_DSN") or "").strip()
SENTRY_ENVIRONMENT = (os.getenv("SENTRY_ENVIRONMENT") or "").strip() or DJANGO_ENV
SENTRY_SAMPLE_RATE = _env_float("SENTRY_SAMPLE_RATE", 1.0)
SENTRY_TRACES_SAMPLE_RATE = _env_float("SENTRY_TRACES_SAMPLE_RATE", 0.0)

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
    return init_sentry(
        dsn=dsn,
        environment=environment,
        release=release,
        sample_rate=sample_rate,
        traces_sample_rate=traces_sample_rate,
        log=logging.getLogger(SETTINGS_LOGGER),
    )


ERROR_TRACKING_ENABLED = _init_error_tracking(
    SENTRY_DSN,
    SENTRY_ENVIRONMENT,
    SENTRY_SAMPLE_RATE,
    SENTRY_TRACES_SAMPLE_RATE,
    release=SENTRY_RELEASE,
)
