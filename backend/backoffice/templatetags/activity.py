"""Recent-activity stream built from the append-only AuditEvent ledger."""

from django import template

from common.models import AuditEvent

register = template.Library()

DEFAULT_LIMIT = 10
MIN_LIMIT = 1
MAX_LIMIT = 50


def _bounded_limit(limit):
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(MIN_LIMIT, min(MAX_LIMIT, value))


@register.inclusion_tag("backoffice/activity_stream.html")
def activity_stream(limit=DEFAULT_LIMIT, order=None):
    # Only ``actor`` is joined: rendering never touches the live ``order``
    # row, whose label can carry the customer's email.
    entries = AuditEvent.objects.select_related("actor").order_by("-created_at", "-id")
    order_id = getattr(order, "pk", None)
    if order_id is not None:
        entries = entries.filter(order_id=order_id)
    rows = list(entries[: _bounded_limit(limit)])
    for entry in rows:
        detail = entry.detail if isinstance(entry.detail, dict) else {}
        # Precomputed so a detail key named "items" cannot shadow dict.items().
        entry.detail_items = list(detail.items())
        object_repr = detail.get("object_repr")
        if isinstance(object_repr, str) and object_repr:
            entry.safe_object_label = object_repr
        elif entry.order_id:
            entry.safe_object_label = f"Order #{entry.order_id}"
        else:
            entry.safe_object_label = ""
    return {"entries": rows}
