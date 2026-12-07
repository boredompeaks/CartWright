"""One replay core for captures recorded during maintenance.

The scheduled ``drain_recorded_captures`` command and the operator's
``replay_maintenance_captures`` command both delegate here, so automatic and
manual reopening cannot drift: the same candidate query, the same idempotent
handler, and the same per-event isolation.
"""

import logging

from .maintenance import maintenance_active
from .models import PaymentEvent
from .state import WEBHOOK_EVENT_CAPTURED
from .webhooks import replay_recorded_event

logger = logging.getLogger(__name__)


def recorded_capture_events():
    """The durable queue: captures recorded but not yet applied or refused."""
    return PaymentEvent.objects.filter(
        event_type=WEBHOOK_EVENT_CAPTURED,
        outcome=PaymentEvent.Outcome.RECORDED,
    ).order_by("id")


def replay_recorded_captures(*, respect_maintenance=True):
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
