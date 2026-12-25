"""One replay core for deliveries recorded but not applied.

The scheduled ``drain_recorded_captures``/``drain_recorded_refunds`` commands
and the operator's ``replay_maintenance_captures`` command all delegate here,
so automatic and manual runs cannot drift: the same candidate queries, the
same idempotent handlers, and the same per-event isolation.
"""

import logging

from django.db.models import QuerySet

from . import recorded_refunds
from .maintenance import maintenance_active
from .models import PaymentEvent
from .state import WEBHOOK_EVENT_CAPTURED, WEBHOOK_REFUND_EVENTS
from .webhooks import replay_recorded_event

logger = logging.getLogger(__name__)


def recorded_capture_events() -> QuerySet[PaymentEvent]:
    """The durable queue: captures recorded but not yet applied or refused."""
    # An unlinked row arrived before its order: the strand healer's, never a drain's.
    return PaymentEvent.objects.filter(
        event_type=WEBHOOK_EVENT_CAPTURED,
        outcome=PaymentEvent.Outcome.RECORDED,
        order__isnull=False,
    ).order_by("id")


def recorded_refund_events() -> QuerySet[PaymentEvent]:
    """The durable queue: refund deliveries recorded but not booked.

    A refund delivery that arrives before its payment is bound cannot find
    the order and is recorded bare; its post-commit reconcile is
    best-effort, so a failed callback would otherwise leave the balance
    overstated with no retry (Devin #299).
    """
    return PaymentEvent.objects.filter(
        event_type__in=WEBHOOK_REFUND_EVENTS,
        outcome=PaymentEvent.Outcome.RECORDED,
    ).order_by("id")


def replay_recorded_captures(*, respect_maintenance: bool = True) -> dict[str, int]:
    """Replay one pass of recorded captures; return outcome counts.

    ``respect_maintenance`` is the scheduled drain's no-op switch: while the
    store is closed, the automatic path leaves the queue alone. The operator
    command passes ``False`` because a replay is safe even then -- the same
    handler re-checks maintenance and returns ``recorded`` for each row.
    A poison row is logged and counted, never allowed to strand the backlog.
    """
    counts = {
        "maintenance": False,
        "examined": 0,
        "applied": 0,
        "recorded": 0,
        "refused": 0,
        "failed": 0,
    }
    if respect_maintenance and maintenance_active():
        counts["maintenance"] = True
        return counts

    for event in recorded_capture_events():
        counts["examined"] += 1
        try:
            outcome = replay_recorded_event(event)
        except Exception:
            counts["failed"] += 1
            logger.exception(
                "recorded capture replay failed for event %s; continuing",
                event.event_id,
            )
            continue
        counts[outcome] += 1
    return counts


def replay_recorded_refunds() -> dict[str, int]:
    """Book one pass of recorded refund deliveries; return pass counts.

    Deliberately not maintenance-gated: a refund is money the provider
    already returned, so booking it is record-keeping, not new money
    movement (the refund webhook itself books during a closure). Each event
    is isolated -- a poison row is logged and counted, never allowed to
    strand the rest -- and booking is idempotent (provider refund id
    upsert under the order lock), so overlapping passes collapse.
    """
    counts = {"examined": 0, "booked": 0, "unbound": 0, "failed": 0}
    for event in recorded_refund_events().iterator():
        counts["examined"] += 1
        if not event.gateway_payment_id:
            counts["unbound"] += 1
            continue
        try:
            booked = recorded_refunds._reconcile_bound_refunds(event.gateway_payment_id)
        except Exception:
            counts["failed"] += 1
            logger.exception(
                "recorded refund reconcile failed for event %s; continuing",
                event.event_id,
            )
            continue
        counts["booked" if booked else "unbound"] += 1
    return counts
