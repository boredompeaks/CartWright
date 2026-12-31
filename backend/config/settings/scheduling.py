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

# REDIS_URL is the single knob for the broker and the result backend; each can be
# overridden. The localhost default carries no password, so a real deployment
# sets its own URL in the environment.
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0").strip()

CELERY_BROKER_URL = (os.getenv("CELERY_BROKER_URL") or REDIS_URL).strip()
CELERY_RESULT_BACKEND = (os.getenv("CELERY_RESULT_BACKEND") or REDIS_URL).strip()

# JSON on every serializer: pickle over a result backend is remote code
# execution. All three already default to json, so this pins the security
# property explicitly rather than inheriting it.
CELERY_TASK_SERIALIZER = "json"

CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]

# One result write per task buys the queued-vs-stuck distinction.
CELERY_TASK_TRACK_STARTED = True

# The store's time zone, not the host's, so sweeps fire at the same hour
# everywhere.
CELERY_TIMEZONE = TIME_ZONE

# Timezone-aware, so beat's arithmetic does not drift across DST.
CELERY_ENABLE_UTC = True

# False: this project owns LOGGING, and celery must not replace it.
CELERY_WORKER_HIJACK_ROOT_LOGGER = False

# Explicit queue so a shared Redis cannot mix another app's tasks in.
CELERY_TASK_DEFAULT_QUEUE = os.getenv("CELERY_TASK_DEFAULT_QUEUE", "cartwright_store")

# Eager mode is a documented single-host deployment option, not a test setting;
# off by default.
CELERY_TASK_ALWAYS_EAGER = _env_bool("CELERY_TASK_ALWAYS_EAGER", False)

# Cadence values are settings so an operator can read them and a test can
# override them.
CELERY_BEAT_EXPIRE_EVERY_MINUTES = _env_positive_int(
    "CELERY_BEAT_EXPIRE_EVERY_MINUTES", 5
)

CELERY_BEAT_DRAIN_OUTBOX_SECONDS = _env_positive_int(
    "CELERY_BEAT_DRAIN_OUTBOX_SECONDS", 60
)

# A capture recorded during maintenance waits for the first tick after the
# store reopens; a minute keeps that backlog from sitting unnoticed.
CELERY_BEAT_DRAIN_RECORDED_CAPTURES_SECONDS = _env_positive_int(
    "CELERY_BEAT_DRAIN_RECORDED_CAPTURES_SECONDS", 60
)

# #122 C4: health stays ok this long after the heartbeat migration, so a deploy
# judged before beat's first drain never flaps. A day, not ticks: it covers only
# the never-stamped window, and web may start before beat. Tradeoff: a beat that
# never started degrades only when the grace lapses.
NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS = _env_positive_int(
    "NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS", 86400
)

# Actual drain cadence (seconds) behind the heartbeat/stale-row expiry in
# ops.services (PR280-devin): unset or non-positive follows
# CELERY_BEAT_DRAIN_OUTBOX_SECONDS, which is correct for Celery beat (the
# five-tick default). Cron deployments running the drain from
# `* * * * *` MUST set this to their cron period (60) when the Celery
# interval is shorter, or /health/ 503s between successful drains.
NOTIFICATION_DRAIN_INTERVAL_SECONDS = _env_int("NOTIFICATION_DRAIN_INTERVAL_SECONDS", 0)

if NOTIFICATION_DRAIN_INTERVAL_SECONDS < 1:
    NOTIFICATION_DRAIN_INTERVAL_SECONDS = None

# Reconciliation and purge run on wall-clock crontabs: an interval restarts on
# every beat recreation, so frequent releases could postpone a daily one forever.
# Reconciliation is hourly (its 24h window covers a missed tick), the purge daily.
CELERY_BEAT_PURGE_HOUR = _env_int("CELERY_BEAT_PURGE_HOUR", 3)

# Stranded held-capture intents (crash between reserve and enqueue) are
# re-enqueued on this tick when the auto-refund flag's worker path is live.
CELERY_BEAT_HELD_CAPTURE_RECONCILE_SECONDS = _env_positive_int(
    "CELERY_BEAT_HELD_CAPTURE_RECONCILE_SECONDS", 60
)

# Refund deliveries recorded before their payment was bound wait for this
# durable retry when the post-commit reconcile could not book them; a minute
# matches the capture drain so both queues age alike.
CELERY_BEAT_DRAIN_RECORDED_REFUNDS_SECONDS = _env_positive_int(
    "CELERY_BEAT_DRAIN_RECORDED_REFUNDS_SECONDS", 60
)

# Stranded-capture healer (D2, parent #86). It drives the same locked capture
# path as the webhook, so the cadence only decides how long captured money sits
# on a pending order when the webhook was missed.
CELERY_BEAT_STRAND_HEAL_SECONDS = _env_positive_int(
    "CELERY_BEAT_STRAND_HEAL_SECONDS", 60
)


def _interval_schedule(seconds):
    """Return a beat entry firing every ``seconds``; crontab cannot express a
    sub-minute cadence. Clamped at 1."""
    return schedule(run_every=max(1, seconds))


def _beat_schedule():
    """Return the beat schedule, keyed by management command name so an
    operator's vocabulary finds each tick.

    Every task calls its command, so the scheduled and manual runs are one
    implementation. The dict is frozen at import; tests override the settings.
    """
    return {
        # Must run well inside RESERVATION_TTL or a hold can sit past its own
        # expiry; 300s is a third of the default, leaving room for late ticks.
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
        # Every minute, the floor crontab can express: a retried row waits its
        # backoff plus up to one tick. In seconds because this cadence is the one
        # an operator may want to tune.
        "drain_notification_outbox": {
            "task": "common.tasks.drain_notification_outbox",
            "schedule": _interval_schedule(CELERY_BEAT_DRAIN_OUTBOX_SECONDS),
        },
        # Daily at an off-hour minute: a retention sweep needs no sub-daily
        # cadence, and the off-hour avoids the shared 00:00 spike.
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
        # Invoices are dated by the event, so a late tick costs nothing.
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

# Money-path sweeps are installed into the live schedule by the beat process
# at startup (config.celery.install_money_path_beat_schedule). Keeping them
# out of the base sweep set means a web/worker process never carries
# scheduling state it does not use; beat composes the complete schedule.
CELERY_BEAT_EXTRA_SCHEDULE = {
    # A signed capture recorded under maintenance is money already in; this
    # tick replays it through the idempotent handler once the store reopens.
    # task: T-20261206-005
    "drain_recorded_captures": {
        "task": "orders.tasks.drain_recorded_captures",
        "schedule": _interval_schedule(CELERY_BEAT_DRAIN_RECORDED_CAPTURES_SECONDS),
    },
    # Durable retry for refund deliveries whose post-commit reconcile could
    # not book them (lock timeout, crash): the event row is the queue.
    "drain_recorded_refunds": {
        "task": "orders.tasks.drain_recorded_refunds",
        "schedule": _interval_schedule(CELERY_BEAT_DRAIN_RECORDED_REFUNDS_SECONDS),
    },
    # Heal tick for held-capture auto-refund intents reserved but never
    # enqueued (crash window); re-enqueue is idempotent at the seam.
    "reconcile_held_capture_refunds": {
        "task": "orders.tasks.reconcile_held_capture_refunds",
        "schedule": _interval_schedule(CELERY_BEAT_HELD_CAPTURE_RECONCILE_SECONDS),
    },
    # D2 (#86): captured money on a pending order whose verify and webhook
    # both died. Drives the shared capture handler, never a second writer.
    "heal_stranded_captures": {
        "task": "orders.tasks.heal_stranded_captures",
        "schedule": _interval_schedule(CELERY_BEAT_STRAND_HEAL_SECONDS),
    },
    "drain_sale_cleanups": {
        "task": "cart.tasks.drain_sale_cleanups",
        "schedule": _interval_schedule(60),
    },
    # Read-only detector only (#86/#115 residual): no compensation writer is
    # scheduled or implied; divergences alert via ops.alerts as before.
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
    # Frequent: a lapsed attempt refuses its own retry until this records it.
    "sweep_refund_reservations": {
        "task": "orders.tasks.sweep_refund_reservations",
        "schedule": _interval_schedule(300),
        "options": {"expires": 290},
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

# Gauges behind the load alerts; an unexecuted tick expires instead of piling up.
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

# Tracking poll (F2/F4): registered ONLY when a carrier adapter is enabled,
# so the disabled-by-default beat schedule is byte-identical to before F2.
# The poll task resolves adapters by provider code, so one entry serves both.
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
