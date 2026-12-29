"""Human-readable display fields for AuditEvent rows.

Pure presentation helpers shared by the dashboard activity stream and the
audit-log page: no DB queries, no templates, no raw JSON or internal ids.
"""

import json

from django.apps import apps

from common.audit_sanitize import is_excluded_field

# Internal/mirror keys that must never reach a staff-facing table.
HIDDEN_KEYS = frozenset(
    {
        "model",
        "object_id",
        "action",
        "object_repr",
        "change_message",
        "request_id",
        "items",
        "trigger",
    }
)

# Keys handled explicitly by the detail formatter.
HANDLED_KEYS = frozenset(
    {"changes", "from_status", "to_status", "change_message", "shipment_id"}
)

MAX_TEXT_LENGTH = 120


def _truncate(text):
    if len(text) <= MAX_TEXT_LENGTH:
        return text
    return text[: MAX_TEXT_LENGTH - 1] + "…"


def _humanize(key):
    text = str(key).replace("_", " ").strip()
    if not text:
        return ""
    return text[0].upper() + text[1:]


def _looks_like_raw(text):
    """Raw JSON or internal identifiers are dropped rather than shown."""
    return (
        any(char in text for char in "{}[]")
        or '":' in text
        or "model:" in text
        or "request_id" in text
    )


def _scalar(value):
    """One safe display string, or None when the value must be hidden."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return str(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or _looks_like_raw(text):
        return None
    return _truncate(text)


def model_display_name(label):
    """Human name for an ``app.model`` label; never echoes the raw label."""
    if not isinstance(label, str) or not label:
        return ""
    try:
        model = apps.get_model(label)
    except (LookupError, ValueError):
        model = None
    if model is not None:
        name = str(model._meta.verbose_name or "")
    else:
        name = label.rsplit(".", 1)[-1].replace("_", " ")
    name = name.strip()
    if not name:
        return ""
    return name[0].upper() + name[1:]


def _object_repr(raw, label, model_name):
    text = raw.strip()
    if not text or _looks_like_raw(text):
        return ""
    if isinstance(label, str) and label and label in text:
        text = text.replace(label, model_name or "")
    if model_name:
        verbose_name = ""
        try:
            model = apps.get_model(label) if isinstance(label, str) else None
        except (LookupError, ValueError):
            model = None
        if model is not None:
            verbose_name = str(model._meta.verbose_name or "")
        for prefix in (verbose_name, model_name):
            if prefix and text.lower().startswith(prefix.lower() + " #"):
                text = model_name + text[len(prefix) :]
                break
    return _truncate(text.strip())


def _format_object(entry, detail):
    label = detail.get("model")
    model_name = model_display_name(label)
    raw = detail.get("object_repr")
    if isinstance(raw, str) and raw.strip():
        cleaned = _object_repr(raw, label, model_name)
        if cleaned:
            return cleaned
    order_id = getattr(entry, "order_id", None)
    if order_id:
        return f"Order #{order_id}"
    object_id = detail.get("object_id")
    if model_name and object_id not in (None, ""):
        return f"{model_name} {object_id}"
    return ""


def _change_message_parts(payload):
    entries = payload if isinstance(payload, list) else [payload]
    parts = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        if "added" in item:
            parts.append("Added")
        if "deleted" in item:
            parts.append("Deleted")
        if "changed" in item:
            changed = item.get("changed")
            fields = changed.get("fields") if isinstance(changed, dict) else None
            labels = (
                [_humanize(name) for name in fields if name]
                if isinstance(fields, (list, tuple))
                else []
            )
            parts.append("Changed: " + ", ".join(labels) if labels else "Changed")
    return "; ".join(parts) if parts else None


def _format_change_message(value):
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.startswith(("[", "{")):
            try:
                return _change_message_parts(json.loads(text))
            except (TypeError, ValueError):
                return None
        if _looks_like_raw(text):
            return None
        return _truncate(text)
    if isinstance(value, (list, dict)):
        return _change_message_parts(value)
    return None


def _change_line(item):
    if isinstance(item, dict):
        field, before, after = (
            item.get("field"),
            item.get("before"),
            item.get("after"),
        )
    elif isinstance(item, (list, tuple)) and len(item) == 3:
        field, before, after = item
    else:
        return None
    if not field or is_excluded_field(field):
        return None
    before_text = _scalar(before) or "—"
    after_text = _scalar(after) or "—"
    return f"{_humanize(field)}: {before_text} → {after_text}"


def format_details(detail):
    """Short human lines for one event's ``detail``; never raw internals."""
    if not isinstance(detail, dict):
        return []
    lines = []
    change = _format_change_message(detail.get("change_message"))
    if change:
        lines.append(change)
    if "from_status" in detail or "to_status" in detail:
        before = _scalar(detail.get("from_status")) or "start"
        after = _scalar(detail.get("to_status")) or "—"
        lines.append(f"Status: {before} → {after}")
    changes = detail.get("changes")
    if isinstance(changes, (list, tuple)):
        for item in changes:
            line = _change_line(item)
            if line:
                lines.append(line)
    for key, value in detail.items():
        if key in HIDDEN_KEYS or key in HANDLED_KEYS or is_excluded_field(key):
            continue
        if isinstance(value, (list, tuple)):
            scalars = [text for item in value if (text := _scalar(item))]
            if not scalars:
                continue
            lines.append(f"{_humanize(key)}: " + ", ".join(scalars))
            continue
        if isinstance(value, dict):
            continue
        text = _scalar(value)
        if text is not None:
            lines.append(f"{_humanize(key)}: {text}")
    shipment_id = _scalar(detail.get("shipment_id"))
    if shipment_id:
        lines.append(f"Shipment #{shipment_id}")
    return lines


def format_action(entry):
    label = entry.get_event_type_display()
    if label == getattr(entry, "event_type", None) and "." in label:
        leaf = label.rpartition(".")[2].replace("_", " ").strip()
        if leaf:
            label = leaf[0].upper() + leaf[1:]
    return label


def format_audit_entry(entry):
    """Safe display dict for one ``AuditEvent``-shaped object."""
    detail = entry.detail if isinstance(entry.detail, dict) else {}
    actor = getattr(entry, "actor", None)
    return {
        "when": entry.created_at,
        "actor": actor.username if actor is not None and actor.username else "—",
        "action": format_action(entry),
        "object": _format_object(entry, detail),
        "details": format_details(detail),
    }
