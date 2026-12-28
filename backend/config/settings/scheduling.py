"""Celery and the beat schedule."""

import os

from celery.schedules import crontab, schedule

from .env import _env_bool, _env_int, _env_positive_int
from .localization import TIME_ZONE
from .shipping import (
    DELHIVERY_ENABLED,
    DELHIVERY_TRACKING_POLL_SECONDS,
    SHIPROCKET_ENABLED,
    SHIPROCKET_TRACKING_POLL_SECONDS,
)

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0").strip()
CELERY_BROKER_URL = (os.getenv("CELERY_BROKER_URL") or REDIS_URL).strip()
CELERY_RESULT_BACKEND = (os.getenv("CELERY_RESULT_BACKEND") or REDIS_URL).strip()

# JSON only: unpickling a result backend is remote code execution.
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_TRACK_STARTED = True

# Store time zone, so sweeps fire at the same hour on every host.
CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = True
CELERY_WORKER_HIJACK_ROOT_LOGGER = False
CELERY_TASK_DEFAULT_QUEUE = os.getenv("CELERY_TASK_DEFAULT_QUEUE", "cartwright_store")
CELERY_TASK_ALWAYS_EAGER = _env_bool("CELERY_TASK_ALWAYS_EAGER", False)

CELERY_BEAT_EXPIRE_EVERY_MINUTES = _env_positive_int(
    "CELERY_BEAT_EXPIRE_EVERY_MINUTES", 5
)

CELERY_BEAT_DRAIN_OUTBOX_SECONDS = _env_positive_int(
    "CELERY_BEAT_DRAIN_OUTBOX_SECONDS", 60
)

CELERY_BEAT_DRAIN_RECORDED_CAPTURES_SECONDS = _env_positive_int(
    "CELERY_BEAT_DRAIN_RECORDED_CAPTURES_SECONDS", 60
)

# How long health stays ok after deploy before the first outbox drain.
NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS = _env_positive_int(
    "NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS", 86400
)

# Cron deployments must set this to their cron period; unset follows beat.
NOTIFICATION_DRAIN_INTERVAL_SECONDS = _env_int("NOTIFICATION_DRAIN_INTERVAL_SECONDS", 0)

if NOTIFICATION_DRAIN_INTERVAL_SECONDS < 1:
    NOTIFICATION_DRAIN_INTERVAL_SECONDS = None

CELERY_BEAT_PURGE_HOUR = _env_int("CELERY_BEAT_PURGE_HOUR", 3)

CELERY_BEAT_HELD_CAPTURE_RECONCILE_SECONDS = _env_positive_int(
    "CELERY_BEAT_HELD_CAPTURE_RECONCILE_SECONDS", 60
)

CELERY_BEAT_DRAIN_RECORDED_REFUNDS_SECONDS = _env_positive_int(
    "CELERY_BEAT_DRAIN_RECORDED_REFUNDS_SECONDS", 60
)

CELERY_BEAT_STRAND_HEAL_SECONDS = _env_positive_int(
    "CELERY_BEAT_STRAND_HEAL_SECONDS", 60
)


def _interval_schedule(seconds):
    return schedule(run_every=max(1, seconds))


def _beat_schedule():
    """Beat entries keyed by management command name."""
    return {
        "expire_reservations": {
            "task": "common.tasks.expire_reservations",
            "schedule": crontab(
                minute=f"*/{CELERY_BEAT_EXPIRE_EVERY_MINUTES}",
                hour="*",
                day_of_week="*",
                day_of_month="*",
                month_of_year="*",
            ),
        },
        "drain_notification_outbox": {
            "task": "common.tasks.drain_notification_outbox",
            "schedule": _interval_schedule(CELERY_BEAT_DRAIN_OUTBOX_SECONDS),
        },
        "purge_notification_outbox": {
            "task": "common.tasks.purge_notification_outbox",
            "schedule": crontab(
                minute="17",
                hour=CELERY_BEAT_PURGE_HOUR,
                day_of_week="*",
                day_of_month="*",
                month_of_year="*",
            ),
        },
        "issue_gst_documents": {
            "task": "common.tasks.issue_gst_documents",
            "schedule": crontab(
                minute="*",
                hour="*",
                day_of_week="*",
                day_of_month="*",
                month_of_year="*",
            ),
        },
    }


CELERY_BEAT_SCHEDULE = _beat_schedule()

# Money-path sweeps, installed only by the beat process
# (config.celery.install_money_path_beat_schedule). Crontabs, not intervals, for
# the daily ones: an interval timer restarts on every beat recreation.
CELERY_BEAT_EXTRA_SCHEDULE = {
    "drain_recorded_captures": {
        "task": "orders.tasks.drain_recorded_captures",
        "schedule": _interval_schedule(CELERY_BEAT_DRAIN_RECORDED_CAPTURES_SECONDS),
    },
    "drain_recorded_refunds": {
        "task": "orders.tasks.drain_recorded_refunds",
        "schedule": _interval_schedule(CELERY_BEAT_DRAIN_RECORDED_REFUNDS_SECONDS),
    },
    "reconcile_held_capture_refunds": {
        "task": "orders.tasks.reconcile_held_capture_refunds",
        "schedule": _interval_schedule(CELERY_BEAT_HELD_CAPTURE_RECONCILE_SECONDS),
    },
    "heal_stranded_captures": {
        "task": "orders.tasks.heal_stranded_captures",
        "schedule": _interval_schedule(CELERY_BEAT_STRAND_HEAL_SECONDS),
    },
    "drain_sale_cleanups": {
        "task": "cart.tasks.drain_sale_cleanups",
        "schedule": _interval_schedule(60),
    },
    "reconcile_payments": {
        "task": "ops.tasks.reconcile_payments",
        "schedule": crontab(
            minute="11",
            hour="*",
            day_of_week="*",
            day_of_month="*",
            month_of_year="*",
        ),
    },
    "sweep_refund_reservations": {
        "task": "orders.tasks.sweep_refund_reservations",
        "schedule": crontab(
            minute="23",
            hour=CELERY_BEAT_PURGE_HOUR,
            day_of_week="*",
            day_of_month="*",
            month_of_year="*",
        ),
    },
    "purge_payment_events": {
        "task": "orders.tasks.purge_payment_events",
        "schedule": crontab(
            minute="37",
            hour=CELERY_BEAT_PURGE_HOUR,
            day_of_week="*",
            day_of_month="*",
            month_of_year="*",
        ),
    },
}

CELERY_BEAT_EXTRA_SCHEDULE["collect_load_metrics"] = {
    "task": "ops.tasks.collect_load_metrics",
    "schedule": _interval_schedule(60),
    "options": {"expires": 55},
}

CELERY_BEAT_EXTRA_SCHEDULE["collect_drift_metrics"] = {
    "task": "ops.tasks.collect_drift_metrics",
    "schedule": _interval_schedule(900),
    "options": {"expires": 850},
}

if SHIPROCKET_ENABLED or DELHIVERY_ENABLED:
    _poll_seconds = (
        SHIPROCKET_TRACKING_POLL_SECONDS
        if SHIPROCKET_ENABLED
        else DELHIVERY_TRACKING_POLL_SECONDS
    )
    CELERY_BEAT_EXTRA_SCHEDULE["poll_shipment_tracking"] = {
        "task": "shipping.tasks.poll_shipment_tracking",
        "schedule": _interval_schedule(_poll_seconds),
    }
