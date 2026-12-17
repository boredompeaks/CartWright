"""Per-transition side-effect contract: lifecycle transitions enqueue their
notification through the shared outbox seam inside the transition's own
transaction, so a rolled-back transition leaves no notification behind.

Each member has a handler in ``common.notifications`` (pinned by
``tests.test_notification_transition_handlers``)."""

import logging
from typing import TYPE_CHECKING

from common import notifications
from common.models import AuditEvent

if TYPE_CHECKING:
    from .models import Order

# A dedicated channel name so deployment log tooling can route side-effect
# failures independently (mirrors common.notifications).
logger = logging.getLogger("orders.events")

# Transition → notification event, keyed on AuditEvent.EventType members: a
# bare non-member string would match nothing and fail silently. "confirmed"
# is deliberately absent — verify_payment's order.paid enqueue owns it.
TRANSITION_EVENTS = {
    "shipped": AuditEvent.EventType.ORDER_SHIPPED,
    "delivered": AuditEvent.EventType.ORDER_DELIVERED,
    "cancelled": AuditEvent.EventType.ORDER_CANCELLED,
}


def notify_transition(order: "Order", from_status: str, to_status: str) -> None:
    """Queue the transition's notification durably inside the caller's
    transaction (issue #110 R2): intent persists before the enqueue attempt,
    so a failed enqueue is replayed, never lost, and cannot roll back."""
    event_type = TRANSITION_EVENTS.get(to_status)
    if event_type is None:
        return
    notifications.enqueue_durable(event_type, {"order": order})
