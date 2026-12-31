"""Privileged-action audit trail and the single sanitizing path into it.

API writes bypass the admin's ``LogEntry``, and structured values must never carry
credential material, so every detail passes through :func:`clean_audit_payload`.
"""

from django.contrib.admin.models import LogEntry

# The sanitizer lives in a dependency-free leaf so common.models can import it
# without cycling back here; these names stay re-exported for existing callers.
from common.audit_sanitize import (  # noqa: F401
    AUDIT_VALUE_MAX_LENGTH,
    EXCLUDED_AUDIT_FIELDS,
    _clean_audit_nested,
    clean_audit_payload,
    clean_audit_value,
    field_changes,
    is_excluded_field,
    model_field_changes,
)
from common.middleware import register_admin_audit_twin
from common.models import AuditEvent


def log_mutation(request, obj, event_type, action, source, changes=()):
    """Record one guarded mutation with its structured before -> after values.

    ``source`` is required so no call site can mislabel the surface. Call inside
    the same transaction as the write, so trail and effect commit together.
    """
    detail = _mutation_detail(obj, action, changes)
    structured = detail.get("changes", [])
    event = AuditEvent.record(
        event_type,
        actor=request.user,
        detail=detail,
        source=source,
    )
    if source == AuditEvent.Source.ADMIN:
        # Tell the admin mirror (common.admin) a structured twin for
        # this object exists in this request, so Django's own log_change
        # does not add a second page row. Server-side registry only —
        # never dedup on the caller-supplied request id.
        register_admin_audit_twin(
            (event.actor_id, obj._meta.label_lower, str(obj.pk)),
            covered_fields=[
                entry["field"]
                for entry in structured
                if isinstance(entry, dict) and "field" in entry
            ],
        )
    return event


def _mutation_detail(obj, action, changes):
    detail = {
        "action": action,
        "model": obj._meta.label_lower,
        "object_id": str(obj.pk),
        "object_repr": clean_audit_value(obj),
    }
    structured = field_changes(changes)
    if structured:
        detail["changes"] = structured
    return detail


def log_api_mutations(request, rows, event_type, action):
    """``log_mutation`` for many API ``(obj, changes)`` rows in one insert."""
    AuditEvent.record_many(
        event_type,
        [_mutation_detail(obj, action, changes) for obj, changes in rows],
        actor=request.user,
        source=AuditEvent.Source.API,
    )


def _via_key(actor):
    key = getattr(actor, "acting_api_key", None)
    return "" if key is None else f" Via API key #{key.pk} ({key.name})."


def log_api_actions(request, objs, action_flag, change_message):
    """``log_api_action`` for many objects in one insert."""
    actor = getattr(request, "user", None)
    if actor is None or actor.pk is None:
        return
    LogEntry.objects.log_actions(
        actor.pk, objs, action_flag, change_message=change_message + _via_key(actor)
    )


def log_api_action(request, obj, action_flag, change_message):
    """Record one privileged staff write performed through the API.

    For a deletion, call before the delete: the collector clears the instance pk
    afterwards. Staff surfaces pass an authenticated user; actorless system
    callers (reconcile command, held-capture auto-refund) pass ``user=None`` and
    are a no-op here - their trail is the call site's AuditEvent mirror.
    """
    actor = getattr(request, "user", None)
    if actor is None or actor.pk is None:
        return None
    return LogEntry.objects.log_actions(
        actor.pk,
        [obj],
        action_flag,
        change_message=change_message + _via_key(actor),
        single_object=True,
    )
