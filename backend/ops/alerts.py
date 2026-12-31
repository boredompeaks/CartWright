"""Admin alert dispatch: plain-transactional email to the configured staff recipients through `common.notifications.send_email`.

Dedup is a per-alert-type cooldown on the dedicated ``alerts`` cache alias; a send failure is logged and swallowed, so an SMTP outage never fails the operation that tripped the alert.
"""

import logging
from collections import defaultdict
from datetime import datetime, timedelta

from django.conf import settings
from django.core.cache import caches
from django.db.models import Q
from django.utils import timezone

from common import notifications
from common.backoff import repeat_due
from common.models import AuditEvent, NotificationIntent, NotificationOutbox
from orders.models import Order, PaymentEvent
from orders.state import WEBHOOK_EVENT_CAPTURED

# Dedicated channel so deployments can route alert output independently.
logger = logging.getLogger("ops.alerts")

# Each key names both templates/emails/<key>.txt and the cache-cooldown entry.
LOW_STOCK = "low_stock"
OUT_OF_STOCK = "out_of_stock"
PAYMENT_FAILURE_SPIKE = "payment_failure_spike"
PAYMENT_RECONCILIATION = "payment_reconciliation"
SECURITY_ALERT = "security_alert"
INTEGRATION_OUTAGE = "integration_outage"
BACKGROUND_JOB_FAILURE = "background_job_failure"
RECORDED_CAPTURE_BACKLOG = "recorded_capture_backlog"
NOTIFICATION_BACKLOG = "notification_backlog"
# Dead letters and intent-persist failures get one cooldown each: they carry
# different triage information, so neither may mute the other.
NOTIFICATION_DEAD_LETTER = "notification_dead_letter"
NOTIFICATION_INTENT_PERSIST_FAILURE = "notification_intent_persist_failure"

# The counts in a backlog alert are exact; the per-section listing is a
# bounded sample so one huge backlog cannot build an unbounded mail body.
NOTIFICATION_BACKLOG_LINE_LIMIT = 20
STRANDED_CAPTURE = "stranded_capture"
REFUND_OUTCOME_UNKNOWN = "refund_outcome_unknown"
REFUND_OUTCOME_UNKNOWN_EVENT = "payment.refund_outcome_unknown"
# Which attempts staff were already told about.
REFUND_UNKNOWN_REPORTED_EVENT = "payment.refund_unknown_reported"
REFUND_UNKNOWN_REPEAT = timedelta(hours=1)
REFUND_FAILED = "refund_failed"
REFUND_FAILED_EVENT = "payment.refund_failed_alert"
REFUND_FAILED_REPORTED_EVENT = "payment.refund_failed_reported"
REFUND_UNCONFIRMED = "refund_unconfirmed"
REFUND_UNCONFIRMED_EVENT = "payment.refund_unconfirmed"
REFUND_UNCONFIRMED_REPORTED_EVENT = "payment.refund_unconfirmed_reported"
BACKUP_STALE = "backup_stale"
SECOND_CAPTURE = "second_capture"

# The audit trail is the record: every container reads it, and a restored dump
# holds only successes older than itself. "staff." gives it an audit category.
BACKUP_SUCCEEDED_EVENT = "staff.backup_succeeded"
# The check runs every drain tick; the default cooldown would mail all day.
BACKUP_STALE_COOLDOWN_SECONDS = 6 * 60 * 60


def _recipients():
    """Parse ALERT_RECIPIENTS into an ordered, de-duplicated list."""
    seen = []
    for raw in settings.ALERT_RECIPIENTS.split(","):
        address = raw.strip()
        if address and address not in seen:
            seen.append(address)
    return seen


def _in_cooldown(alert_key):
    """True when an alert of this type was sent within the cooldown window.

    The get-then-set is deliberately not atomic (a race costs one duplicate
    mail). A cache exception on either step is logged and the caller still
    attempts the alert, so a cache outage never silently suppresses it.
    """
    cooldown_key = f"alerts:cooldown:{alert_key}"
    try:
        if caches["alerts"].get(cooldown_key) is not None:
            return True
    except Exception:
        logger.exception(
            "alert %s cooldown get failed; attempting alert despite cache failure",
            alert_key,
        )
    try:
        caches["alerts"].set(
            cooldown_key,
            True,
            timeout=settings.ALERT_COOLDOWN_SECONDS,
        )
    except Exception:
        logger.exception(
            "alert %s cooldown set failed; attempting alert despite cache failure",
            alert_key,
        )
    return False


def _send(alert_key, context, subject, cooldown_key=None, cooldown_seconds=None):
    """One cooldown-checked send through the single email path.

    Returns True when a mail actually left (test/observability seam);
    suppressed and failed sends both return False.

    ``cooldown_key`` separates the template identity from the dedup identity.
    It exists for alert families whose classes must each get one mail in the
    same run (payment reconciliation): same template, one cooldown per class,
    so a second class is not silenced by the first.
    """
    sent = False
    try:
        # Cooldown cache failure: the suppression check runs inside the same
        # try as the send, so a raisable cache backend degrades to an
        # attempted (worst case un-deduped) mail, never a 500 in the
        # dashboard/health flow that tripped the alert.
        effective_key = cooldown_key or alert_key
        if _in_cooldown(effective_key):
            logger.info("alert %s suppressed (cooldown)", effective_key)
            return False
        for recipient in _recipients():
            # Per-recipient isolation: one failing mailbox must not abandon
            # the rest of the staff list.
            try:
                notifications.send_email(
                    f"alert_{alert_key}", context, subject, recipient
                )
                sent = True
            except Exception:
                logger.exception("alert %s send to %s failed", alert_key, recipient)
        # Only a delivered mail earns the longer window; a failed send retries.
        if sent and cooldown_seconds:
            caches["alerts"].set(
                f"alerts:cooldown:{effective_key}", True, timeout=cooldown_seconds
            )
    except Exception:
        # Log-only: the alert must never break the flow that detected the problem.
        logger.exception("alert %s dispatch failed", alert_key)
    return sent


def _product_lines(rows):
    lines = []
    for row in rows:
        lines.append(f"- {row['name']} (id {row['id']}): {row['stock']} in stock")
    return lines


def _notify_stock_breach(alert_key, subject, rows):
    if not rows or not _recipients():
        return False
    return _send(
        alert_key,
        {
            "products": rows,
            "product_lines": _product_lines(rows),
            "threshold": settings.LOW_STOCK_THRESHOLD,
        },
        subject,
    )


def notify_low_stock(rows):
    """Low-stock breach: any product at 0 < stock <= LOW_STOCK_THRESHOLD, from the id/name/stock dicts the caller already computed."""
    return _notify_stock_breach(
        LOW_STOCK,
        "Low stock alert",
        rows,
    )


def notify_out_of_stock(rows):
    """Out-of-stock breach: products at exactly 0 units."""
    return _notify_stock_breach(
        OUT_OF_STOCK,
        "Out of stock alert",
        rows,
    )


def _failure_rows(recent):
    """Render the failed-payment AuditEvent instances for the alert body."""
    return [
        f"- {row.event_type} order {row.order_id} at {row.created_at:%Y-%m-%d %H:%M:%S}"
        for row in recent
    ]


def notify_payment_failure_spike(recent):
    """Payment-failure spike: at least PAYMENT_FAILURE_SPIKE_COUNT failed attempts within the trailing window.

    ``recent`` is the caller-filtered AuditEvent queryset; the alert counts and renders whatever crossed the threshold.
    """
    if len(recent) < settings.PAYMENT_FAILURE_SPIKE_COUNT or not _recipients():
        return False
    return _send(
        PAYMENT_FAILURE_SPIKE,
        {
            "count": len(recent),
            "window_seconds": settings.PAYMENT_FAILURE_SPIKE_WINDOW_SECONDS,
            "failure_lines": _failure_rows(recent),
        },
        "Payment failure spike alert",
    )


def notify_payment_reconciliation(
    divergence_class, label, window_start, window_end, lines
):
    """Payment reconciliation divergence, one alert per class.

    Trigger site: ``manage.py reconcile_payments`` (NEW-P1-1a), the read-only
    sweep that compares local captures and refunds with the gateway. The class
    is part of the cooldown identity rather than only the body: one run can
    find several classes at once and each is its own operator problem, while a
    rerun of the same class inside the cooldown stays suppressed - the sweep is
    meant to be scheduled, and the same unresolved divergence should not email
    on every tick.

    ``lines`` are the already-rendered divergence rows; the command owns
    detection and this function only decides whether and where a mail goes.
    """
    if not lines or not _recipients():
        return False
    return _send(
        PAYMENT_RECONCILIATION,
        {
            "divergence_class": divergence_class,
            "label": label,
            "window_start": window_start,
            "window_end": window_end,
            "count": len(lines),
            "lines": lines,
        },
        f"Payment reconciliation divergence: {label}",
        cooldown_key=f"{PAYMENT_RECONCILIATION}:{divergence_class}",
    )


def queue_refund_outcome_unknown(refunds, *, now):
    _queue_refund_alert(
        refunds,
        now=now,
        event=REFUND_OUTCOME_UNKNOWN_EVENT,
        reported_event=REFUND_UNKNOWN_REPORTED_EVENT,
    )


def queue_refund_unconfirmed(refunds, *, now):
    """Refunds the gateway holds whose status this store cannot read."""
    _queue_refund_alert(
        refunds,
        now=now,
        event=REFUND_UNCONFIRMED_EVENT,
        reported_event=REFUND_UNCONFIRMED_REPORTED_EVENT,
    )


def queue_refund_failed(refund, gateway_refund_id, *, booked):
    """A refund the gateway failed; ``booked`` when the books still say paid."""
    _queue_refund_alert(
        [refund],
        now=timezone.now(),
        event=REFUND_FAILED_EVENT,
        reported_event=REFUND_FAILED_REPORTED_EVENT,
        extra={"gateway_refund_id": gateway_refund_id, "booked": booked},
    )


def _queue_refund_alert(refunds, *, now, event, reported_event, extra=None):
    """Queue one mail per recipient for the attempts staff should hear about.

    A new attempt on a refund already reported waits longer each time. Durable,
    so a mail outage delays it instead of losing it. Call inside a transaction
    holding the rows.
    """
    recipients = _recipients()
    if not refunds or not recipients:
        return
    attempts = {
        refund.pk: (
            refund.gateway_attempted_at.isoformat()
            if refund.gateway_attempted_at
            else ""
        )
        for refund in refunds
    }
    reported: defaultdict[int, dict[str, datetime]] = defaultdict(dict)
    for detail, at in AuditEvent.objects.filter(
        event_type=reported_event,
        created_at__gte=min(refund.created_at for refund in refunds),
    ).values_list("detail", "created_at"):
        reported[detail.get("refund_id")][detail.get("attempted_at")] = at
    fresh = [
        r
        for r in refunds
        if attempts[r.pk] not in reported[r.pk]
        and repeat_due(
            list(reported[r.pk].values()), now=now, first_wait=REFUND_UNKNOWN_REPEAT
        )
    ]
    if not fresh:
        return
    shown = fresh[:NOTIFICATION_BACKLOG_LINE_LIMIT]
    context = {
        **(extra or {}),
        "count": len(fresh),
        "more": len(fresh) - len(shown),
        "rows": [
            {"refund": r.pk, "order": r.order_id, "amount": r.amount} for r in shown
        ],
    }
    for recipient in recipients:
        intent = notifications.enqueue_durable(
            event,
            {**context, "recipient": recipient},
            occurrence=now.isoformat(),
        )
        if intent is None:
            raise RuntimeError("the refund alert could not be queued")
    AuditEvent.record_many(
        reported_event,
        [{"refund_id": r.pk, "attempted_at": attempts[r.pk]} for r in fresh],
    )


def _register_refund_alert(name, event, subject):
    def requests(context):
        return [
            notifications.SendRequest(
                "email", context["recipient"], f"alert_{name}", subject, context
            )
        ]

    notifications.register_notification_handler(
        event, requests, category="payment", template=f"alert_{name}"
    )


_register_refund_alert(
    REFUND_OUTCOME_UNKNOWN,
    REFUND_OUTCOME_UNKNOWN_EVENT,
    "Refunds with an unknown gateway outcome",
)
_register_refund_alert(
    REFUND_FAILED, REFUND_FAILED_EVENT, "A refund failed at the gateway"
)
_register_refund_alert(
    REFUND_UNCONFIRMED,
    REFUND_UNCONFIRMED_EVENT,
    "Refunds the gateway has not confirmed",
)


def notify_stranded_capture(order_id, gateway_payment_id, resolution, reason):
    """Captured money a healer could not turn into a clean sale.

    Trigger site: ``orders.strand_healer`` (D2). ``held`` means the capture is
    bound refundable, ``unresolved`` means even that failed - both need a
    human. Cooldown is per order/payment/resolution so one stranded item does
    not mail on every tick, while a different item still does.
    """
    if not _recipients():
        return False
    return _send(
        STRANDED_CAPTURE,
        {
            "order_id": order_id,
            "gateway_payment_id": gateway_payment_id or "(unknown)",
            "resolution": resolution,
            "reason": reason or "(none)",
        },
        f"Stranded capture {resolution}: order {order_id}",
        cooldown_key=(
            f"{STRANDED_CAPTURE}:{order_id}:{gateway_payment_id}:{resolution}"
        ),
    )


def notify_second_capture(order, extra_payment_id, amount):
    """A second captured payment on one order; True when a mail left.

    Trigger site: ``manage.py reconcile_payments``. Only ids and the amount go
    out: no customer or card data.
    """
    if not _recipients():
        return False
    # Legacy rows have no order number; the id still finds them.
    number = order.order_number or f"#{order.id}"
    return _send(
        SECOND_CAPTURE,
        {
            "order_id": order.id,
            "order_number": number,
            "bound_payment_id": order.razorpay_payment_id,
            "extra_payment_id": extra_payment_id,
            "amount": amount,
        },
        f"Order {number} was paid twice",
        cooldown_key=f"{SECOND_CAPTURE}:{extra_payment_id}",
    )


def notify_security_change(detail_text):
    """Security-sensitive account change: a password reset succeeded; ``detail_text`` is the audit-safe identity line."""
    if not _recipients():
        return False
    return _send(
        SECURITY_ALERT,
        {"detail": detail_text},
        "Security-sensitive account change",
    )


# Every verify_payment failure branch records one of these, so the spike is
# counted from the audit trail.
FAILURE_EVENT_TYPES = (
    "payment.signature_rejected",
    "payment.order_not_found",
    "payment.reference_mismatch",
    "payment.stock_conflict",
    "payment.coupon_invalid",
)


def check_payment_failure_spike(now=None):
    """Declared spike rule: at least PAYMENT_FAILURE_SPIKE_COUNT failed attempts in the trailing window fire one alert, cooldown-deduped.

    Reads the AuditEvent trail and never raises; returns True when an alert mail left.
    """
    if not _recipients():
        return False
    now = now or timezone.now()
    window_start = now - timedelta(
        seconds=settings.PAYMENT_FAILURE_SPIKE_WINDOW_SECONDS
    )
    recent = AuditEvent.objects.filter(
        event_type__in=FAILURE_EVENT_TYPES,
        created_at__gte=window_start,
        created_at__lte=now,
    ).order_by("-created_at")
    return notify_payment_failure_spike(recent)


def notify_integration_outage(detail_text):
    """Integration outage: a /health/ check failed; the polled probe's cooldown protects the inbox, and recovery is not notified."""
    if not _recipients():
        return False
    return _send(
        INTEGRATION_OUTAGE,
        {"detail": detail_text},
        "Integration outage alert",
    )


def _backlog_rows(rows):
    """Render stale recorded-capture PaymentEvent rows for the alert body."""
    return [
        f"- {row.event_id} recorded at {row.created_at:%Y-%m-%d %H:%M:%S}"
        for row in rows
    ]


def notify_recorded_capture_backlog(rows):
    """Recorded-capture backlog: captures the drain has not applied in time.

    ``rows`` is the caller-filtered stale set (recorded ``payment.captured``
    events older than RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS); the alert
    counts and renders whatever crossed the threshold.
    """
    if not rows or not _recipients():
        return False
    return _send(
        RECORDED_CAPTURE_BACKLOG,
        {
            "count": len(rows),
            "threshold_seconds": settings.RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS,
            "backlog_lines": _backlog_rows(rows),
        },
        "Recorded capture backlog alert",
    )


def check_recorded_capture_backlog(now=None):
    """Stale-backlog rule: a recorded capture older than the threshold alerts.

    Reads the PaymentEvent replay queue (outcome=recorded captures) and
    never raises for the no-recipient case; returns True when a mail left.
    The comparison is strict: a capture exactly at the threshold has not
    yet been undrained "older than" it, so it does not fire.
    """
    if not _recipients():
        return False
    now = now or timezone.now()
    cutoff = now - timedelta(seconds=settings.RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS)
    stale = list(
        PaymentEvent.objects.filter(
            event_type=WEBHOOK_EVENT_CAPTURED,
            outcome=PaymentEvent.Outcome.RECORDED,
            order__isnull=False,
            created_at__lt=cutoff,
        ).order_by("created_at", "id")
    )
    return notify_recorded_capture_backlog(stale)


def _drain_interval_seconds():
    """Cadence of the scheduler running the drain, mirroring the S2 health rule.

    Kept as a local copy instead of importing ``ops.services``: ``ops.services``
    already imports this module, and a function-level back-import would add a
    third cycle to the pinned import graph (#70 ratchet). A test pins that the
    two definitions agree.
    """
    for value in (
        getattr(settings, "NOTIFICATION_DRAIN_INTERVAL_SECONDS", None),
        getattr(settings, "CELERY_BEAT_DRAIN_OUTBOX_SECONDS", 60),
    ):
        if value is None:
            continue
        try:
            seconds = int(value)
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            return seconds
    return 60


def _notification_stale_seconds():
    """Five drain ticks, the same window the S2 health gate calls stale."""
    return 5 * _drain_interval_seconds()


def _outbox_lines(rows, stamp_field):
    """Bounded operator lines for outbox rows; never the payload (it can hold
    customer data and one-time token material)."""
    return [
        f"- outbox pk={row['pk']} {row['event_type']} status={row['status']} "
        f"{stamp_field}={row[stamp_field]:%Y-%m-%d %H:%M:%S}"
        for row in rows
    ]


def _intent_lines(rows):
    """Bounded operator lines for pending intents, same payload rule."""
    return [
        f"- intent pk={row['pk']} {row['event_type']} attempts={row['attempts']} "
        f"created={row['created_at']:%Y-%m-%d %H:%M:%S}"
        for row in rows
    ]


def notify_notification_backlog(
    *,
    stale_seconds=0,
    claimable_stale=0,
    claimable_lines=(),
    pending_intent_stale=0,
    intent_lines=(),
    expired_undelivered=0,
    expired_lines=(),
    dead_outbox=0,
    dead_intents=0,
    dead_lines=(),
    purged_undelivered=0,
    purged_lines=(),
    cooldown_key=None,
):
    """One summary mail for stuck/owed notification rows.

    Callers are the drain tick (aged claimable, aged unleased intent,
    expired-undelivered, dead-lettered summary) and the retention purge
    (undelivered rows it deleted). Counts are exact, lines are a bounded
    sample. DEAD rows stay in the summary until an operator retries or removes
    them, deliberately: DEAD is unresolved, and the transition alert can be
    cooldown-suppressed or lost with a rolled-back intent transaction (H4).
    Returns True when at least one mail left.
    """
    if not (
        claimable_stale
        or pending_intent_stale
        or expired_undelivered
        or dead_outbox
        or dead_intents
        or purged_undelivered
    ):
        return False
    if not _recipients():
        return False
    return _send(
        NOTIFICATION_BACKLOG,
        {
            "stale_seconds": stale_seconds,
            "claimable_stale": claimable_stale,
            "claimable_lines": claimable_lines,
            "pending_intent_stale": pending_intent_stale,
            "intent_lines": intent_lines,
            "expired_undelivered": expired_undelivered,
            "expired_lines": expired_lines,
            "dead_outbox": dead_outbox,
            "dead_intents": dead_intents,
            "dead_lines": dead_lines,
            "purged_undelivered": purged_undelivered,
            "purged_lines": purged_lines,
            "line_limit": NOTIFICATION_BACKLOG_LINE_LIMIT,
        },
        "Notification backlog alert",
        cooldown_key=cooldown_key,
    )


def check_notification_backlog(now=None):
    """Worker-tick backlog rule for the notification pipeline (#110 S3).

    Fires on the first of: a claimable outbox row still unclaimed five drain
    intervals after it came due, an unleased PENDING intent that old, an
    expired-undelivered row, or any DEAD outbox/intent row. Cooldown-deduped
    through ``_send`` under its own key. Never raises for the no-recipient
    case; returns True when a mail left.
    """
    if not _recipients():
        return False
    now = now or timezone.now()
    stale_seconds = _notification_stale_seconds()
    stale_before = now - timedelta(seconds=stale_seconds)
    outbox_status = NotificationOutbox.Status
    undelivered = Q(status__in=(outbox_status.PENDING, outbox_status.FAILED))
    claimable_stale = NotificationOutbox.objects.filter(
        undelivered, next_attempt_at__lt=stale_before, expires_at__gt=now
    )
    expired = NotificationOutbox.objects.filter(undelivered, expires_at__lte=now)
    dead_outbox = NotificationOutbox.objects.filter(status=outbox_status.DEAD)
    intent_status = NotificationIntent.Status
    intent_stale = NotificationIntent.objects.filter(
        Q(status=intent_status.PENDING),
        Q(claimed_until__isnull=True) | Q(claimed_until__lte=now),
        created_at__lt=stale_before,
    )
    dead_intents = NotificationIntent.objects.filter(status=intent_status.DEAD)

    claimable_count = claimable_stale.count()
    intent_count = intent_stale.count()
    expired_count = expired.count()
    dead_outbox_count = dead_outbox.count()
    dead_intent_count = dead_intents.count()
    dead_lines = []
    if dead_outbox_count:
        dead_lines += _outbox_lines(
            dead_outbox.order_by("-created_at", "-pk").values(
                "pk", "event_type", "status", "created_at"
            )[:NOTIFICATION_BACKLOG_LINE_LIMIT],
            "created_at",
        )
    if dead_intent_count:
        dead_lines += [
            f"- dead intent pk={row['pk']} {row['event_type']} "
            f"attempts={row['attempts']} created={row['created_at']:%Y-%m-%d %H:%M:%S}"
            for row in dead_intents.order_by("-created_at", "-pk").values(
                "pk", "event_type", "attempts", "created_at"
            )[:NOTIFICATION_BACKLOG_LINE_LIMIT]
        ]
    return notify_notification_backlog(
        stale_seconds=stale_seconds,
        claimable_stale=claimable_count,
        claimable_lines=(
            _outbox_lines(
                claimable_stale.order_by("next_attempt_at", "pk").values(
                    "pk", "event_type", "status", "next_attempt_at"
                )[:NOTIFICATION_BACKLOG_LINE_LIMIT],
                "next_attempt_at",
            )
            if claimable_count
            else ()
        ),
        pending_intent_stale=intent_count,
        intent_lines=(
            _intent_lines(
                intent_stale.order_by("created_at", "pk").values(
                    "pk", "event_type", "attempts", "created_at"
                )[:NOTIFICATION_BACKLOG_LINE_LIMIT]
            )
            if intent_count
            else ()
        ),
        expired_undelivered=expired_count,
        expired_lines=(
            _outbox_lines(
                expired.order_by("expires_at", "pk").values(
                    "pk", "event_type", "status", "expires_at"
                )[:NOTIFICATION_BACKLOG_LINE_LIMIT],
                "expires_at",
            )
            if expired_count
            else ()
        ),
        dead_outbox=dead_outbox_count,
        dead_intents=dead_intent_count,
        dead_lines=dead_lines,
    )


def last_backup_at():
    """When backup_db last succeeded, or None if it never has."""
    return (
        AuditEvent.objects.filter(event_type=BACKUP_SUCCEEDED_EVENT)
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )


def check_backup_age(now=None):
    """Alert when the last good backup is too old; True when a mail left.

    With none recorded, the oldest order says how long the store has been live,
    so a new install stays quiet.
    """
    hours = settings.BACKUP_ALERT_MAX_AGE_HOURS
    if hours <= 0 or settings.DEBUG or not _recipients():
        return False
    cutoff = (now or timezone.now()) - timedelta(hours=hours)
    last = last_backup_at()
    if last is None:
        live_since = (
            Order.objects.order_by("created_at")
            .values_list("created_at", flat=True)
            .first()
        )
        if live_since is None or live_since >= cutoff:
            return False
    elif last >= cutoff:
        return False
    return _send(
        BACKUP_STALE,
        {"last_backup_at": last, "max_age_hours": hours},
        "Database backup is out of date",
        cooldown_seconds=max(
            BACKUP_STALE_COOLDOWN_SECONDS, settings.ALERT_COOLDOWN_SECONDS
        ),
    )


def notify_background_job_failure(detail_text, cooldown_key=None):
    """Background job failure: a queued notification was dead-lettered; the row's ``last_error`` is the diagnosis.

    Raised beside the dead-letter transition and log-only, so a drain pass cannot abort on the alert.
    """
    if not _recipients():
        return False
    return _send(
        BACKGROUND_JOB_FAILURE,
        {"detail": detail_text},
        "Background job failure alert",
        cooldown_key=cooldown_key,
    )


def notify_intent_persist_failure(event_type, reason):
    """Admin alert for an intent write that failed, leaving no row to replay.

    Runs in the worker (``send_notification_persist_failure_alert``), never on
    the request path, and owns a cooldown bucket separate from dead letters:
    one class of failure must never mute the other.
    """
    return notify_background_job_failure(
        f"notification intent could not be persisted event={event_type!r}: {reason}",
        cooldown_key=NOTIFICATION_INTENT_PERSIST_FAILURE,
    )


def dead_letter_alert(pk, event_type, attempts, reason):
    """Admin alert for one dead-lettered notification row.

    Registered into ``common.notifications`` from the ops boot seam
    (``OpsConfig.ready`` imports ``ops.checks``); ``reason`` is the
    already-bounded error text. The pk/event/attempts prefix is the
    ops-triaged contract an operator needs to find the row.
    """
    notify_background_job_failure(
        f"notification outbox row {pk} (event {event_type!r}) was "
        f"dead-lettered after {attempts} attempt(s): {reason}",
        cooldown_key=NOTIFICATION_DEAD_LETTER,
    )
