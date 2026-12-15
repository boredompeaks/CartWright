"""Admin alert dispatch: plain-transactional email to the configured staff recipients through `common.notifications.send_email`.

Dedup is a per-alert-type cooldown on the dedicated ``alerts`` cache alias; a send failure is logged and swallowed, so an SMTP outage never fails the operation that tripped the alert.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import caches
from django.utils import timezone

from common import notifications
from common.models import AuditEvent
from orders.models import PaymentEvent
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


def _send(alert_key, context, subject, cooldown_key=None):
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
            created_at__lt=cutoff,
        ).order_by("created_at", "id")
    )
    return notify_recorded_capture_backlog(stale)


def notify_background_job_failure(detail_text):
    """Background job failure: a queued notification was dead-lettered; the row's ``last_error`` is the diagnosis.

    Raised beside the dead-letter transition and log-only, so a drain pass cannot abort on the alert.
    """
    if not _recipients():
        return False
    return _send(
        BACKGROUND_JOB_FAILURE,
        {"detail": detail_text},
        "Background job failure alert",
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
        f"dead-lettered after {attempts} attempt(s): {reason}"
    )
