"""Recent-activity stream built from the append-only AuditEvent ledger."""

from django import template

from backoffice.audit_format import format_audit_entry
from common.models import AuditEvent
from common.permissions import may_view_audit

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


@register.inclusion_tag("backoffice/activity_stream.html", takes_context=True)
def activity_stream(context, limit=DEFAULT_LIMIT, order=None):
    # The ledger names actors across every domain: same gate as /admin/audit-log/,
    # enforced here so no page that embeds the stream can widen it.
    if not may_view_audit(getattr(context.get("request"), "user", None)):
        return {"visible": False}
    # Only ``actor`` is joined: rendering never touches the live ``order``
    # row, whose label can carry the customer's email.
    entries = AuditEvent.objects.select_related("actor").order_by("-created_at", "-id")
    order_id = getattr(order, "pk", None)
    if order_id is not None:
        entries = entries.filter(order_id=order_id)
    rows = list(entries[: _bounded_limit(limit)])
    for entry in rows:
        entry.display = format_audit_entry(entry)
    return {"visible": True, "entries": rows}
