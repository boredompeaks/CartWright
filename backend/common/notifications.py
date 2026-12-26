"""In-process and queued notification service.

``send_email`` is the single send path; ``dispatch``/``dispatch_on_commit`` send
inline or post-commit, and ``enqueue`` records the intent in the outbox for the
drain loop to deliver at-least-once.
"""

import json
import logging
from collections import namedtuple
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from typing import Protocol, runtime_checkable

from django.apps import apps
from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError, connection, models, transaction
from django.db.models import Count
from django.template.loader import render_to_string
from django.utils import timezone

from common.models import (
    AuditEvent,
    NotificationDrainHeartbeat,
    NotificationIntent,
    NotificationOutbox,
)

# Re-exported: existing callers import these from common.notifications.
from common.notification_registry import (  # noqa: F401
    _NOTIFICATION_HANDLERS,
    NotificationHandlerRegistration,
    _derived_category,
    category_for_event,
    get_handler_registration,
    registered_notification_handlers,
    template_name_for_event,
)

# Dedicated channel so deployments can route notification output in log tooling.
logger = logging.getLogger("common.notifications")


def send_email(template_name, context, subject, recipient, *, reference=None):
    """Render ``emails/<template_name>.txt`` and send it to one recipient.

    The single send path (task: T-20261118-009), with the sender always from settings.
    Raises on failure; ``dispatch`` wraps it for sends that must never break a transaction.
    """
    message = render_to_string(f"emails/{template_name}.txt", context)
    send_mail(
        subject,
        message,
        settings.DEFAULT_FROM_EMAIL,
        [recipient],
        fail_silently=False,
    )
    logger.info("email sent template=%s reference=%s", template_name, reference)


@dataclass(frozen=True)
class SendRequest:
    """One concrete send a handler asks a channel to perform."""

    channel: str
    recipient: str
    template: str
    subject: str
    context: dict = field(default_factory=dict)
    reference: object = None


@runtime_checkable
class Channel(Protocol):
    """A delivery channel: ``send`` raises on failure, never swallows it."""

    name: str

    def send(self, request) -> None: ...


# The seam's public name; ``Channel`` stays the short alias.
NotificationChannel = Channel


class EmailChannel:
    """The email adapter: wraps :func:`send_email`, the single send path."""

    name = "email"

    def send(self, request):
        send_email(
            request.template,
            request.context,
            request.subject,
            request.recipient,
            reference=request.reference,
        )


# Channels stay here (they are delivery adapters, not registry state); the
# handler registry itself lives in common.notification_registry.
_CHANNELS: dict[str, Channel] = {"email": EmailChannel()}
CHANNELS = _CHANNELS

# Legacy derived view (not a literal): event -> send-through wrapper, kept so
# pre-registry callers/tests invoking a handler directly still send.
_EVENT_HANDLERS: dict[str, Callable] = {}
_LEGACY_WRAPPERS: dict[str, Callable] = {}


def _normalize_requests(requests):
    if requests is None:
        return []
    if isinstance(requests, SendRequest):
        return [requests]
    return list(requests)


def _send_one(request):
    channel = _CHANNELS.get(request.channel)
    if channel is None:
        raise LookupError(f"no notification channel registered for {request.channel!r}")
    channel.send(request)


def _send_requests(requests):
    for request in _normalize_requests(requests):
        _send_one(request)


def _legacy_handler(entry):
    def handler(context=None):
        _send_requests(entry.handler(context or {}))

    return handler


def register_notification_handler(
    event,
    handler,
    *,
    channels=("email",),
    category=None,
    template=None,
    terminal_scrub_keys=(),
):
    """Register ``handler(ctx) -> list[SendRequest]`` for ``event``.

    ``channels`` names (or carries) the channels this event is queued per
    channel for; ``category`` declares the AuditEvent category for
    :meth:`AuditEvent.record`, defaulting to the dotted prefix when that
    prefix is itself a category. ``terminal_scrub_keys`` names payload keys
    removed at DONE/DEAD, when replay can no longer read them (PR225-delta1).
    """
    event_name = str(event)
    if not event_name:
        raise ValueError("notification event name must not be empty")
    if not callable(handler):
        raise TypeError(f"handler for {event_name!r} is not callable")
    if isinstance(channels, (str,)) or hasattr(channels, "send"):
        channels = (channels,)
    names = []
    for item in channels:
        if isinstance(item, str):
            name = item
        elif callable(getattr(item, "send", None)) and isinstance(
            getattr(item, "name", None), str
        ):
            register_notification_channel(item)
            name = item.name
        else:
            raise TypeError(f"notification channel {item!r} is not a channel name")
        if name and name not in names:
            names.append(name)
    if not names:
        raise ValueError(f"handler for {event_name!r} declares no channel")
    if category is not None:
        category = str(AuditEvent.Category(str(category)))
    else:
        category = _derived_category(event_name)
    entry = NotificationHandlerRegistration(
        event=event_name,
        handler=handler,
        channels=tuple(names),
        category=category,
        template=template,
        terminal_scrub_keys=(
            (terminal_scrub_keys,)
            if isinstance(terminal_scrub_keys, str)
            else tuple(terminal_scrub_keys or ())
        ),
    )
    _NOTIFICATION_HANDLERS[event_name] = entry
    wrapper = _legacy_handler(entry)
    _EVENT_HANDLERS[event_name] = wrapper
    _LEGACY_WRAPPERS[event_name] = wrapper
    return entry


def unregister_notification_handler(event):
    """Remove a registration (test isolation); returns the entry or None."""
    event_name = str(event)
    _EVENT_HANDLERS.pop(event_name, None)
    _LEGACY_WRAPPERS.pop(event_name, None)
    return _NOTIFICATION_HANDLERS.pop(event_name, None)


def _patched_legacy_handler(event_name):
    """A shim entry replaced after registration (mock.dict seam), or None."""
    shim = _EVENT_HANDLERS.get(event_name)
    if shim is None or shim is _LEGACY_WRAPPERS.get(event_name):
        return None
    return shim


def handler_for(event):
    """The registered callable for ``event``, or None."""
    entry = get_handler_registration(event)
    return entry.handler if entry is not None else None


def register_notification_channel(channel):
    """Register a channel adapter by its ``name``; it must conform."""
    name = getattr(channel, "name", None)
    if not isinstance(name, str) or not name:
        raise TypeError("notification channel needs a non-empty string name")
    if not callable(getattr(channel, "send", None)):
        raise TypeError(f"notification channel {name!r} has no callable send")
    _CHANNELS[name] = channel
    return channel


register_channel = register_notification_channel


def unregister_notification_channel(name):
    return _CHANNELS.pop(str(name), None)


def get_notification_channel(name):
    return _CHANNELS.get(str(name))


def _notify_order_paid(context):
    """order.paid -> order-confirmation email (task: T-20261118-009)."""
    order = context.get("order")
    if order is None:
        # S1/R1: no order, no mail. Raise so the drain retries/dead-letters
        # loudly instead of stamping SENT on an empty send list.
        raise UnresolvableNotification("dispatch order.paid: missing order in context")
    return [
        SendRequest(
            "email",
            # Account email or guest address; ``order.user.email`` raises on guests.
            order.recipient,
            "order_confirmation",
            # PR #148: customer-facing reference is order_number, as in status mails.
            f"Your Cartwright order {order.order_number} is confirmed",
            {
                "order": order,
                "frontend_url": settings.FRONTEND_URL,
                # Guests have no account history; the template points them at
                # the token-bound tracking form instead (never the token).
                "is_guest": order.user_id is None,
            },
            order.pk,
        )
    ]


def _send_order_status(context, template_name, subject, *, event_label):
    """Lifecycle-transition mail, following ``_notify_order_paid`` exactly."""
    order = context.get("order")
    if order is None:
        # S1/R1: as in _notify_order_paid, never a silent empty success.
        raise UnresolvableNotification(
            f"dispatch {event_label}: missing order in context"
        )
    return [
        SendRequest(
            "email",
            order.recipient,
            template_name,
            subject.format(order_number=order.order_number),
            {
                "order": order,
                "frontend_url": settings.FRONTEND_URL,
                # Guests have no account history; templates point them at the
                # token-bound tracking form instead (never the token itself).
                "is_guest": order.user_id is None,
                "refund": context.get("refund"),
                "refund_amount": context.get("refund_amount"),
                "return_request": context.get("return_request"),
            },
            order.pk,
        )
    ]


def _notify_order_shipped(context):
    """order.shipped -> order-shipped email (issue #110)."""
    return _send_order_status(
        context,
        "order_shipped",
        "Your Cartwright order {order_number} has shipped",
        event_label="order.shipped",
    )


def _notify_order_delivered(context):
    """order.delivered -> order-delivered email (issue #110)."""
    return _send_order_status(
        context,
        "order_delivered",
        "Your Cartwright order {order_number} has been delivered",
        event_label="order.delivered",
    )


def _notify_order_cancelled(context):
    """order.cancelled -> order-cancelled email (issue #110)."""
    return _send_order_status(
        context,
        "order_cancelled",
        "Your Cartwright order {order_number} was cancelled",
        event_label="order.cancelled",
    )


def _notify_refund_settled(context):
    """refund.settled -> refund-settled email (issue #110)."""
    return _send_order_status(
        context,
        "refund_settled",
        "Your Cartwright order {order_number} refund has been settled",
        event_label="refund.settled",
    )


def _notify_return_approved(context):
    """return.approved -> return-approved email (issue #110)."""
    return _send_order_status(
        context,
        "return_approved",
        "Your Cartwright order {order_number} return was approved",
        event_label="return.approved",
    )


def _notify_return_received(context):
    """return.received -> return-received email (issue #110)."""
    return _send_order_status(
        context,
        "return_received",
        "Your Cartwright order {order_number} return was received",
        event_label="return.received",
    )


# Builtins register through the same registry any new module uses; only
# order.paid needs a template override (its file is order_confirmation.txt,
# not the order_paid convention). refund/return declare categories here
# because their prefixes are not AuditEvent categories.
register_notification_handler(
    AuditEvent.EventType.ORDER_PAID,
    _notify_order_paid,
    channels=("email",),
    category="order",
    template="order_confirmation",
)
# A guest has no order history, and COD never reaches order.paid: without this
# mail a closed tab leaves no order number to recover the order with.
register_notification_handler(
    "order.cod_placed",
    _notify_order_paid,
    category="order",
    template="order_confirmation",
)
register_notification_handler(
    AuditEvent.EventType.ORDER_SHIPPED, _notify_order_shipped, category="order"
)
register_notification_handler(
    AuditEvent.EventType.ORDER_DELIVERED, _notify_order_delivered, category="order"
)
register_notification_handler(
    AuditEvent.EventType.ORDER_CANCELLED, _notify_order_cancelled, category="order"
)
register_notification_handler(
    AuditEvent.EventType.REFUND_SETTLED, _notify_refund_settled, category="payment"
)
register_notification_handler(
    AuditEvent.EventType.RETURN_APPROVED, _notify_return_approved, category="order"
)
register_notification_handler(
    AuditEvent.EventType.RETURN_RECEIVED, _notify_return_received, category="order"
)

# The vocabulary in declaration order: ``__members__`` because mypy does not
# model Django's Choices metaclass ``__iter__``.
_EVENT_TYPE_MEMBERS = tuple(AuditEvent.EventType.__members__.values())

# The same vocabulary as a set, built from the tuple above; members are str
# subclasses and compare equal to their values.
_EVENT_TYPE_VALUES = frozenset(_EVENT_TYPE_MEMBERS)


def events_without_handler():
    """Vocabulary members that dispatch to nothing, in declaration order.

    Makes the gap between a recordable event and a delivered notification
    addressable, so a missing handler can be asserted against.
    """
    return tuple(
        member
        for member in _EVENT_TYPE_MEMBERS
        if _NOTIFICATION_HANDLERS.get(str(member)) is None
    )


def dispatch(event_type, context=None):
    """Send the notification bound to a business event. Never raises.

    Send failures are logged and swallowed so a mail outage cannot break the
    transaction. This sends inline with locks held; prefer ``enqueue`` or
    ``dispatch_on_commit`` where that matters.
    """
    entry = _NOTIFICATION_HANDLERS.get(str(event_type))
    if entry is None:
        # Handler-less is always WARNING (issue #110): a known member with
        # no handler is a content gap the customer never sees, and an
        # unknown name can never match; neither may fail silently.
        known = event_type in _EVENT_TYPE_VALUES
        logger.warning(
            "dispatch %s: no notification registered%s",
            event_type,
            ""
            if known
            else " (not an AuditEvent.EventType member, so no handler can "
            "ever match it)",
        )
        return
    try:
        patched = _patched_legacy_handler(str(event_type))
        if patched is not None:
            patched(context or {})
        else:
            _send_requests(entry.handler(context or {}))
    except Exception:
        logger.exception("Notification dispatch failed for event %s", event_type)


def dispatch_on_commit(event_type, context=None):
    """Register ``dispatch`` to run once the caller's transaction commits.

    Releases ``select_for_update`` locks before the SMTP round trip; a rollback
    discards the callback. Still on the response path, so latency is unchanged.
    """
    transaction.on_commit(lambda: dispatch(event_type, context))


# A stored context value is an identifier, never prose. Over-long values RAISE
# rather than truncate: a cut URL still looks like a link but fails at the
# customer, so the caller must find out at the call site.
PAYLOAD_VALUE_MAX_LENGTH = 200


class NotificationPayloadError(ValueError):
    """A context value that must not be queued: over-long and not a reference."""


class UnresolvableNotification(LookupError):
    """A stored reference cannot be turned back into a live row.

    A defined outcome, not a crash: every failure mode maps here so a drain loop
    can catch one class and close the row out.
    """


def _describe(value):
    """One context value in a form a table row can hold.

    A model becomes a label/pk reference and containers recurse. Decimals become
    strings (money stays exact), lazy strings are forced here, and sets are sorted
    so the dedup key is stable across workers.
    """
    if isinstance(value, models.Model):
        return {"label": value._meta.label_lower, "pk": value.pk}
    if isinstance(value, dict):
        return {str(key): _describe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_describe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        # Sorted by canonical JSON form so the order is process-independent.
        return sorted((_describe(item) for item in value), key=_canonical)
    if value is None or isinstance(value, (bool, int)):
        return value
    text = str(value)
    if len(text) > PAYLOAD_VALUE_MAX_LENGTH:
        raise NotificationPayloadError(
            f"context value is {len(text)} characters; a queued notification "
            f"value is an identifier and must be at most "
            f"{PAYLOAD_VALUE_MAX_LENGTH} characters. Refusing rather than "
            f"truncating: a cut credential renders as a plausible-looking "
            f"broken link."
        )
    return text


def serialize_context(context):
    """The drainable form of a context: references and scalars.

    Deliberately not run through the audit scrubber: notification payloads
    legitimately hold one-time tokens, so deletion on a clock (``expires_at`` plus
    the purge command) is the compensating control.
    """
    if not isinstance(context, dict):
        return {}
    return {str(key): _describe(value) for key, value in context.items()}


def _canonical(value):
    """Canonical JSON text of a value: independent of key order and
    ``PYTHONHASHSEED``."""
    return json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))


def _is_reference(value):
    """True for the exact shape :func:`_describe` writes for a model.

    A dotted label is required so a caller's own two-key mapping is not mistaken
    for one; malformed labels reach ``apps.get_model`` and raise there.
    """
    return (
        isinstance(value, dict)
        and set(value) == {"label", "pk"}
        and isinstance(value["label"], str)
        and "." in value["label"]
    )


def _dedup_key(event_type, payload, occurrence=None, channel="email"):
    """The canonical identity of one queued notification, used to collapse
    duplicate enqueues.

    One row per (event, channel, payload, occurrence): a non-email channel
    is part of the identity so its failure never resends another channel.
    Email keeps the pre-channel key byte-identical, so pending pre-upgrade
    intents/rows still dedup and replay instead of duplicating. It carries
    no send state (at-least-once comes from the locked claim, not this
    key); ``occurrence`` is the escape hatch for a deliberate repeat. This
    single helper is the only dedup formula (enqueue, intent, replay).
    """
    identity = {
        "event_type": str(event_type),
        "payload": payload,
        "occurrence": occurrence,
    }
    channel_name = str(channel or "email")
    if channel_name != "email":
        identity["channel"] = channel_name
    return _canonical(identity)


def resolve_context(payload):
    """Rebuild a live context from a stored payload, re-reading every reference
    at drain time so the notification reflects current state.

    Raises :class:`UnresolvableNotification` when a row is gone, so the loop can
    dead-letter it instead of retrying forever.
    """
    resolved = {}
    for key, value in (payload or {}).items():
        resolved[key] = _resolve_value(key, value)
    return resolved


def _resolve_value(key, value):
    # The reference check comes first: a reference is itself a two-key mapping.
    if _is_reference(value):
        return _load_reference(key, value["label"], value["pk"])
    if isinstance(value, dict):
        return {
            name: _resolve_value(f"{key}.{name}", item) for name, item in value.items()
        }
    if isinstance(value, list):
        return [_resolve_value(key, item) for item in value]
    return value


def _load_reference(key, label, pk):
    """Re-read one stored reference, or raise ``UnresolvableNotification``.

    ``ValueError`` is caught alongside ``LookupError`` because ``apps.get_model``
    raises it for a malformed label, and a drain loop must catch one class.
    """
    try:
        model = apps.get_model(label)
    except (LookupError, ValueError):
        raise UnresolvableNotification(
            f"no model registered for {label!r} (context key {key!r})"
        ) from None
    try:
        return model._default_manager.get(pk=pk)
    except (model.DoesNotExist, ValueError, TypeError):
        raise UnresolvableNotification(
            f"{label} pk={pk!r} referenced by context key {key!r} is gone"
        ) from None


def enqueue(event_type, context=None, occurrence=None, channel=None):
    """Record the intent to notify, inside the caller's transaction.

    One outbox row per declared channel (or only ``channel`` when given).
    Returns the first row created, or ``None`` when there is no handler or
    every channel is already queued. The write is deliberately transactional
    (not ``on_commit``) and a failure propagates: rolling back beats silently
    losing the customer's mail.
    """
    entry = _NOTIFICATION_HANDLERS.get(str(event_type))
    if entry is None:
        # Same rule as dispatch (issue #110): handler-less always warns,
        # so an enqueued transition can never vanish silently.
        known = event_type in _EVENT_TYPE_VALUES
        logger.warning(
            "enqueue %s: no notification registered%s",
            event_type,
            ""
            if known
            else " (not an AuditEvent.EventType member, so no handler can "
            "ever match it)",
        )
        return None
    payload = serialize_context(context or {})
    channels = (str(channel),) if channel else entry.channels
    first_row = None
    for channel_name in channels:
        dedup_key = _dedup_key(event_type, payload, occurrence, channel=channel_name)
        try:
            with transaction.atomic():
                row = NotificationOutbox.objects.create(
                    event_type=str(event_type),
                    dedup_key=dedup_key,
                    payload=payload,
                    channel=channel_name,
                )
        except IntegrityError:
            # Already queued for this channel: a retried hook or the second
            # of two paths for one event. The existing row stands; this says
            # nothing about whether it was ever SENT.
            logger.info(
                "notification already queued event=%s occurrence=%s dedup_key=%s",
                event_type,
                occurrence,
                dedup_key,
            )
            continue
        if first_row is None:
            first_row = row
    return first_row


# --- Durable intent + replay (issue #110 R2) --------------------------------
# enqueue_durable persists intent in the caller's transaction FIRST, then
# attempts the outbox enqueue; failure leaves PENDING, never lost, never
# rolled back. Replay (drain tick + replay_notification_intents command)
# retries until DONE or the attempt bound dead-letters loudly via ops.alerts.
DEFAULT_INTENT_MAX_ATTEMPTS = 5
IntentReplayResult = namedtuple(
    "IntentReplayResult", ["examined", "delivered", "failed", "dead"]
)


def _intent_max_attempts():
    return _setting("NOTIFICATION_INTENT_MAX_ATTEMPTS", DEFAULT_INTENT_MAX_ATTEMPTS)


def _record_intent_failure(intent, error):
    """Count one failed attempt; dead-letter at the bound + alert. Never raises
    into the caller's money transaction (Devin #194): a bookkeeping failure is
    logged and the intent simply stays PENDING for the next replay."""
    return _record_intent_failure_at(
        intent, error, intent.attempts + 1, intent.attempts
    )


def _record_intent_failure_at(
    intent, error, attempts, observed_attempts, keep_error=False
):
    # PR194-delta1: conditional on observed attempts+PENDING, so a racing
    # sweep/terminal stamp is never overwritten or double-counted.
    exhausted = attempts >= _intent_max_attempts()
    error_text = _error_text(error)
    if keep_error and intent.last_error:
        error_text = intent.last_error
    # PR225-delta1: DEAD is terminal too, so declared scrub keys go with it.
    scrubbed = _terminal_scrubbed_payload(intent) if exhausted else None
    updates = {
        "attempts": attempts,
        "claimed_until": None,
        "last_error": error_text,
        "status": (
            NotificationIntent.Status.DEAD
            if exhausted
            else NotificationIntent.Status.PENDING
        ),
    }
    if scrubbed is not None:
        updates["payload"] = scrubbed
    try:
        with transaction.atomic():
            updated = NotificationIntent.objects.filter(
                pk=intent.pk,
                status=NotificationIntent.Status.PENDING,
                attempts=observed_attempts,
            ).update(**updates)
    except Exception:
        logger.exception(
            "notification intent failure could not be recorded pk=%s", intent.pk
        )
        return "failed"
    if not updated:
        logger.warning("notification intent failure lost race pk=%s", intent.pk)
        return "failed"
    intent.attempts = attempts
    if scrubbed is not None:
        intent.payload = scrubbed
    if exhausted:
        logger.error(
            "notification intent dead-lettered pk=%s event=%s attempts=%d error=%s",
            intent.pk,
            intent.event_type,
            attempts,
            _error_text(error),
        )

        # PR194-delta1: never SMTP inside atomic; on_commit may lose this
        # ops-only alert, but the DEAD row + error log above remain.
        def send_alert():
            try:
                _alert_dead_letter(intent.pk, intent.event_type, attempts, error)
            except Exception:
                logger.exception(
                    "notification intent dead-letter alert failed pk=%s", intent.pk
                )

        if connection.in_atomic_block:
            transaction.on_commit(send_alert)
        else:
            send_alert()
        return "dead"
    logger.warning(
        "notification intent enqueue failed, will replay pk=%s event=%s attempt=%d error=%s",
        intent.pk,
        intent.event_type,
        attempts,
        _error_text(error),
    )
    return "failed"


def _claim_intent(intent):
    # intent-claim-race: attempts CAS + a live lease IS the claim, released
    # by the outcome stamp; a fresh post-claim snapshot sees the lease.
    now = timezone.now()
    lease = now + timedelta(
        seconds=_setting(
            "NOTIFICATION_OUTBOX_LEASE_SECONDS", DEFAULT_CLAIM_LEASE_SECONDS
        )
    )
    try:
        with transaction.atomic():
            claimed = (
                NotificationIntent.objects.filter(
                    pk=intent.pk,
                    status=NotificationIntent.Status.PENDING,
                    attempts=intent.attempts,
                )
                .filter(
                    models.Q(claimed_until__isnull=True)
                    | models.Q(claimed_until__lte=now)
                )
                .update(attempts=models.F("attempts") + 1, claimed_until=lease)
            )
    except Exception:
        logger.exception("notification intent claim failed pk=%s", intent.pk)
        return None
    if not claimed:
        return None
    intent.attempts += 1
    intent.claimed_until = lease
    return intent.attempts


def _terminal_scrubbed_payload(intent):
    # PR225-delta1: payload minus the event's declared terminal-scrub keys,
    # or None when none are declared/present. Terminal rows are never replayed.
    entry = _NOTIFICATION_HANDLERS.get(str(intent.event_type))
    keys = getattr(entry, "terminal_scrub_keys", ()) if entry else ()
    payload = intent.payload if isinstance(intent.payload, dict) else {}
    if not keys or not any(key in payload for key in keys):
        return None
    return {key: value for key, value in payload.items() if key not in keys}


def _mark_intent_done(intent):
    """Stamp DONE; never raises. Conditional (PR194-delta1) so a racing DEAD
    stamp is never overwritten. A failed stamp leaves PENDING for replay."""
    scrubbed = _terminal_scrubbed_payload(intent)
    updates = {
        "status": NotificationIntent.Status.DONE,
        "claimed_until": None,
        "last_error": "",
    }
    if scrubbed is not None:
        updates["payload"] = scrubbed
    try:
        with transaction.atomic():
            updated = NotificationIntent.objects.filter(
                pk=intent.pk,
                status=NotificationIntent.Status.PENDING,
                attempts=intent.attempts,
            ).update(**updates)
    except Exception:
        logger.exception("notification intent DONE stamp failed pk=%s", intent.pk)
        return False
    if updated and scrubbed is not None:
        intent.payload = scrubbed
    return bool(updated)


# PR194-delta3: outbox dedup row (key derived as in enqueue) proves delivery.
# S1/R2: only a LIVE row counts (PENDING/FAILED will send, SENT has sent);
# a DEAD or expired row proves the mail was not captured and must not
# stamp the intent DONE.
def _intent_enqueued(intent):
    payload = serialize_context(intent.payload)
    key = _dedup_key(
        intent.event_type,
        payload,
        intent.occurrence or None,
        channel=getattr(intent, "channel", "email") or "email",
    )
    return NotificationOutbox.objects.filter(
        dedup_key=key,
        status__in=(
            NotificationOutbox.Status.PENDING,
            NotificationOutbox.Status.FAILED,
            NotificationOutbox.Status.SENT,
        ),
        expires_at__gt=timezone.now(),
    ).exists()


def _attempt_intent(intent, context):
    """One enqueue attempt for an intent; raises on failure.

    S1/R2: ``enqueue`` returning None only means dedup, so success also
    requires the standing row to be live (see ``_intent_enqueued``);
    a DEAD/expired dedup row is a failed attempt, never DONE.
    """
    if intent.last_error.startswith("NotificationPayloadError:"):
        # Deterministic poison: the stored payload could never serialize, so
        # replaying it would loop forever without the bound below.
        raise NotificationPayloadError(intent.last_error)
    entry = _NOTIFICATION_HANDLERS.get(str(intent.event_type))
    if entry is None:
        raise LookupError(f"no notification registered for {intent.event_type!r}")
    kwargs = {}
    if intent.occurrence:
        kwargs["occurrence"] = intent.occurrence
    # Single-channel intents keep the legacy enqueue call shape; multi-channel
    # intents enqueue only their own channel, so one channel's replay never
    # resends another.
    if len(entry.channels) != 1:
        kwargs["channel"] = getattr(intent, "channel", "email") or "email"
    enqueue(intent.event_type, context, **kwargs)
    if not _intent_enqueued(intent):
        raise LookupError(
            f"no live notification outbox row for {intent.event_type!r} "
            "(dedup row missing, dead-lettered, or expired)"
        )


def _alert_intent_persist_failure(event_type, error):
    """R3: a persist failure has no durable row, so it must not stay log-only.

    Dispatches through the ops-registered hook (never a direct import), and
    defers out of the caller's transaction so alert SMTP never runs inside a
    money block. Never raises: the ERROR log at the call site is the floor.
    """
    hook = _PERSIST_FAILURE_HOOK
    reason = _error_text(error)

    def send_alert():
        if hook is None:
            logger.warning(
                "notification intent persist failed with no alert hook event=%s",
                event_type,
            )
            return
        try:
            hook(str(event_type), reason)
        except Exception:
            logger.exception(
                "notification intent persist-failure alert failed event=%s",
                event_type,
            )

    if connection.in_atomic_block:
        transaction.on_commit(send_alert)
    else:
        send_alert()


def enqueue_durable(event_type, context=None, occurrence=None):
    """Persist intent, then enqueue; never raises for an enqueue failure.

    Returns the intent row, or None only when the intent write itself fails
    (logged at ERROR and alerted: the DB that must hold both rows is refusing
    writes). Callers inside money transactions rely on this to commit the
    operation while the notification stays replayable.
    """
    context = context or {}
    try:
        payload = serialize_context(context)
        poison = ""
    except Exception as exc:
        payload, poison = {}, _error_text(exc)
    entry = _NOTIFICATION_HANDLERS.get(str(event_type))
    channels = entry.channels if entry is not None else ("email",)
    intents = []
    try:
        with transaction.atomic():
            for channel_name in channels:
                intent, _created = NotificationIntent.objects.get_or_create(
                    dedup_key=_dedup_key(
                        event_type, payload, occurrence, channel=channel_name
                    ),
                    defaults={
                        "event_type": str(event_type),
                        "payload": payload,
                        "last_error": poison,
                        "channel": channel_name,
                        "occurrence": str(occurrence)
                        if occurrence is not None
                        else None,
                    },
                )
                intents.append(intent)
    except Exception as exc:
        logger.exception(
            "notification intent could not be persisted event=%s", event_type
        )
        _alert_intent_persist_failure(event_type, exc)
        return None
    if poison:
        for intent in intents:
            _record_intent_failure(intent, NotificationPayloadError(poison))
        return intents[0]
    for intent in intents:
        try:
            # PR271-delta2: the attempt runs in its own savepoint. A
            # DatabaseError in its outbox SELECT (timeout/cancel/serialization)
            # aborts the CALLER's transaction, and a money caller would then
            # roll back a capture the gateway already took; the savepoint
            # contains it so the failure is recorded and replayed instead.
            with transaction.atomic():
                _attempt_intent(intent, context)
        except Exception as exc:
            logger.exception(
                "notification enqueue failed; intent persisted for replay event=%s",
                event_type,
            )
            _record_intent_failure(intent, exc)
            continue
        _mark_intent_done(intent)
    return intents[0]


def replay_pending_notification_intents(batch_size=None):
    """Replay PENDING intents into the outbox, oldest first, bounded.

    A successful attempt marks DONE (outbox dedup makes a crash after the
    enqueue harmless); failures count toward the dead-letter bound.
    """
    limit = batch_size or _setting(
        "NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE", DEFAULT_DRAIN_BATCH_SIZE
    )
    examined = delivered = failed = dead = 0
    pending = NotificationIntent.objects.filter(
        status=NotificationIntent.Status.PENDING
    ).order_by("created_at", "pk")[:limit]
    for intent in list(pending):
        examined += 1
        # PR194-delta2: cap on entry; crash-after-claim spent the last attempt.
        # PR194-delta3: enqueue landed but DONE stamp lost -> outbox row proves
        # delivery; stamp DONE instead of a false DEAD + alert.
        if intent.attempts >= _intent_max_attempts():
            if _intent_enqueued(intent):
                if _mark_intent_done(intent):
                    delivered += 1
                continue
            outcome = _record_intent_failure_at(
                intent,
                RuntimeError("attempts exhausted"),
                intent.attempts,
                intent.attempts,
                keep_error=True,
            )
            dead += outcome == "dead"
            continue
        claimed_attempts = _claim_intent(intent)
        if claimed_attempts is None:
            continue
        try:
            _attempt_intent(intent, intent.payload)
        except Exception as exc:
            outcome = _record_intent_failure_at(
                intent, exc, claimed_attempts, claimed_attempts
            )
            if outcome == "dead":
                dead += 1
            else:
                failed += 1
            continue
        if _mark_intent_done(intent):
            delivered += 1
    return IntentReplayResult(
        examined=examined, delivered=delivered, failed=failed, dead=dead
    )


# FAILED is claimable and DEAD is not: that one line IS the dead-letter, so a
# poison row stops consuming batches without triage.
CLAIMABLE_STATUSES = (
    NotificationOutbox.Status.PENDING,
    NotificationOutbox.Status.FAILED,
)

# Fallbacks so a settings module predating a key cannot break the worker.
DEFAULT_DRAIN_BATCH_SIZE = 100
DEFAULT_CLAIM_LEASE_SECONDS = 60
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_RETRY_BASE_SECONDS = 30
DEFAULT_RETRY_MAX_SECONDS = 3600

# Clamp before shifting: a hand-edited row could carry a huge attempts value and
# hang the worker computing the backoff.
_BACKOFF_EXPONENT_CAP = 16

# Truncated, not refused: refusing would discard the failure reason, which is
# what a dead-letter exists to say. The full traceback goes to the log.
LAST_ERROR_MAX_LENGTH = 500


class DrainOutcome(Enum):
    """What one row's turn in the loop produced; named values so a typo cannot
    create a sixth bucket."""

    SENT = "sent"
    FAILED = "failed"
    DEAD = "dead"
    VANISHED = "vanished"


# Written out because mypy rejects a computed namedtuple field list; a test pins
# the fields to DrainOutcome.
DrainResult = namedtuple(
    "DrainResult", ["sent", "failed", "dead", "vanished", "examined"]
)


def _setting(name, default):
    """One worker knob, with the documented fallback so a missing key cannot stop
    delivery."""
    return getattr(settings, name, default)


def claimable_notifications(now=None):
    """The rows a worker may take right now, oldest first; the one definition of
    the claim predicate. A read-only peek: no lock and no join, so the nullable
    ``FOR UPDATE`` failure cannot arise."""
    now = now or timezone.now()
    return NotificationOutbox.objects.filter(
        status__in=CLAIMABLE_STATUSES,
        next_attempt_at__lte=now,
        expires_at__gt=now,
    ).order_by("created_at", "pk")


def claim_next_notification(now=None, batch_size=None):
    """Take exclusive ownership of one claimable row (its pk), or return None.

    The claim is one short transaction that does not span the send. Locking alone
    would not exclude a second worker, because it re-reads the committed row, so
    the lease write makes the predicate false from the instant the claim commits.
    """
    now = now or timezone.now()
    limit = batch_size or _setting(
        "NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE", DEFAULT_DRAIN_BATCH_SIZE
    )
    # Must outlast EMAIL_TIMEOUT but not the scheduler interval, or a crashed
    # worker's row sits idle needlessly.
    lease = now + timedelta(
        seconds=_setting(
            "NOTIFICATION_OUTBOX_LEASE_SECONDS", DEFAULT_CLAIM_LEASE_SECONDS
        )
    )
    for pk in claimable_notifications(now).values_list("pk", flat=True)[:limit]:
        claimed = _claim(pk, now, lease)
        if claimed is not None:
            return claimed
    return None


def _claim(pk, now, lease):
    """Lock one candidate, re-check it under the lock, and take it; None means
    another worker won the race."""
    with transaction.atomic():
        row = NotificationOutbox.objects.select_for_update().filter(pk=pk).first()
        if (
            row is None
            or row.status not in CLAIMABLE_STATUSES
            or row.next_attempt_at > now
            or row.expires_at <= now
        ):
            return None
        # Incremented by the CLAIM, before the send, so a worker that dies here
        # still spends an attempt.
        row.attempts += 1
        row.next_attempt_at = lease
        row.save(update_fields=["attempts", "next_attempt_at"])
        return row.pk


def retry_delay_seconds(attempts):
    """How long to wait before the attempt after number ``attempts``.

    Exponential and capped; both ends are settings. No jitter, deliberately, so an
    operator can predict ``next_attempt_at`` from ``attempts``.
    """
    base = _setting(
        "NOTIFICATION_OUTBOX_RETRY_BASE_SECONDS", DEFAULT_RETRY_BASE_SECONDS
    )
    cap = _setting("NOTIFICATION_OUTBOX_RETRY_MAX_SECONDS", DEFAULT_RETRY_MAX_SECONDS)
    exponent = max(0, min(attempts - 1, _BACKOFF_EXPONENT_CAP))
    return min(cap, base * (2**exponent))


def _record_success(pk):
    """Stamp a row whose send completed.

    Conditional, so a racing purge cannot make a lost row look delivered. UPDATE,
    never ``save()``, because save() would re-INSERT a purged row.
    """
    updated = NotificationOutbox.objects.filter(pk=pk).update(
        status=NotificationOutbox.Status.SENT,
        sent_at=timezone.now(),
        last_error="",
    )
    if not updated:
        logger.info("notification outbox row vanished before its stamp pk=%s", pk)
        return DrainOutcome.VANISHED
    logger.info("notification outbox row sent pk=%s", pk)
    return DrainOutcome.SENT


# The operator alert for dead-lettered rows is registered from the ops boot
# seam (OpsConfig.ready imports ops.checks): ops imports common (the correct
# layer direction), so common must not import ops back. The slot keeps the
# alert one call away without a lazy import.
_DEAD_LETTER_HOOK = None


def register_dead_letter_hook(hook):
    """Register ``hook(pk, event_type, attempts, reason_text)`` for dead letters."""
    global _DEAD_LETTER_HOOK
    _DEAD_LETTER_HOOK = hook
    return hook


# Same seam for an intent write that failed before any row existed: the hook
# queues the alert (the request path must never send SMTP inline), and only
# the ops boot registration knows whether that queue is Celery or something
# else. Never imported back from common.
_PERSIST_FAILURE_HOOK = None


def register_persist_failure_hook(hook):
    """Register ``hook(event_type, reason_text)`` for failed intent writes."""
    global _PERSIST_FAILURE_HOOK
    _PERSIST_FAILURE_HOOK = hook
    return hook


# Post-drain hooks: the worker-driven alert surface for the drain tick. The
# drain command (the beat task and a cron deployment run the same one) calls
# them after its pass; ops registers its checks at the same boot seam as the
# dead-letter hook, so common still never imports ops.
_POST_DRAIN_HOOKS: list[Callable[[], object]] = []


def register_post_drain_hook(hook: Callable[[], object]) -> Callable[[], object]:
    """Register ``hook()`` to run after every non-status drain pass."""
    _POST_DRAIN_HOOKS.append(hook)
    return hook


def run_post_drain_hooks():
    """Run every registered post-drain hook, isolating one failure from the rest."""
    for hook in tuple(_POST_DRAIN_HOOKS):
        try:
            hook()
        except Exception:
            logger.exception("post-drain hook %r failed", hook)


def _alert_dead_letter(pk, event_type, attempts, reason):
    """Dispatch the admin alert for one row that has just been dead-lettered.

    Never raises into the caller: the dead-letter transition is already
    committed, and a failing alert must not abort the drain pass.
    """
    hook = _DEAD_LETTER_HOOK
    if hook is None:
        logger.warning(
            "notification outbox row dead-lettered with no alert hook pk=%s", pk
        )
        return
    try:
        hook(pk, event_type, attempts, _error_text(reason))
    except Exception:
        logger.exception("notification outbox row dead-letter alert failed pk=%s", pk)


def _record_failure(pk, event_type, attempts, error):
    """Count one failed attempt: retry later, or dead-letter it now.

    The decision is ``attempts >= max`` and nothing else; error-type triage by
    message text is how a retry loop retries a permanent refusal forever.
    """
    exhausted = attempts >= _setting(
        "NOTIFICATION_OUTBOX_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS
    )
    updated = NotificationOutbox.objects.filter(pk=pk).update(
        status=(
            NotificationOutbox.Status.DEAD
            if exhausted
            else NotificationOutbox.Status.FAILED
        ),
        next_attempt_at=timezone.now()
        + timedelta(seconds=retry_delay_seconds(attempts)),
        last_error=_error_text(error),
    )
    if not updated:
        logger.info(
            "notification outbox row vanished before its failure was recorded pk=%s",
            pk,
        )
        return DrainOutcome.VANISHED
    if exhausted:
        logger.error(
            "notification outbox row dead-lettered pk=%s attempts=%d error=%s",
            pk,
            attempts,
            _error_text(error),
        )
        _alert_dead_letter(pk, event_type, attempts, error)
        return DrainOutcome.DEAD
    logger.warning(
        "notification outbox row failed, will retry pk=%s attempt=%d error=%s",
        pk,
        attempts,
        _error_text(error),
    )
    return DrainOutcome.FAILED


def _dead_letter(pk, event_type, attempts, reason):
    """Close out a row no attempt could fix: no reschedule, because an
    unresolvable reference fails identically forever."""
    updated = NotificationOutbox.objects.filter(pk=pk).update(
        status=NotificationOutbox.Status.DEAD,
        last_error=_error_text(reason),
    )
    if not updated:
        logger.info(
            "notification outbox row vanished before it was closed out pk=%s", pk
        )
        return DrainOutcome.VANISHED
    logger.error(
        "notification outbox row dead-lettered pk=%s reason=%s",
        pk,
        _error_text(reason),
    )
    _alert_dead_letter(pk, event_type, attempts, reason)
    return DrainOutcome.DEAD


def _error_text(error):
    """A bounded, typed description; the class name tells operator problems
    apart even when backend formatting varies."""
    text = f"{type(error).__name__}: {error}"
    if len(text) <= LAST_ERROR_MAX_LENGTH:
        return text
    return text[: LAST_ERROR_MAX_LENGTH - 3] + "..."


def _deliver(pk):
    """Send one claimed row and record the outcome; raises only on a DB fault.

    The handler is called directly, not through ``dispatch``: a worker that cannot
    see a failure cannot retry it. A database error is not swallowed, because the
    pass must not report successes it never recorded.
    """
    row = NotificationOutbox.objects.filter(pk=pk).first()
    if row is None:
        return DrainOutcome.VANISHED
    try:
        context = resolve_context(row.payload)
    except UnresolvableNotification as exc:
        return _dead_letter(pk, row.event_type, row.attempts, exc)
    entry = _NOTIFICATION_HANDLERS.get(str(row.event_type))
    channel_name = getattr(row, "channel", "email") or "email"
    if entry is None:
        # A handler existed at enqueue and not now: no retry can produce one.
        return _dead_letter(
            pk,
            row.event_type,
            row.attempts,
            f"no notification registered for event {row.event_type!r}",
        )
    if channel_name not in entry.channels:
        return _dead_letter(
            pk,
            row.event_type,
            row.attempts,
            f"no notification registered for event {row.event_type!r} "
            f"channel {channel_name!r}",
        )
    try:
        patched = _patched_legacy_handler(str(row.event_type))
        if patched is not None:
            patched(context)
            return _record_success(pk)
        requests = _normalize_requests(entry.handler(context))
        matching = [r for r in requests if r.channel == channel_name]
        if requests and not matching:
            raise LookupError(
                f"handler for {row.event_type!r} returned no request "
                f"for channel {channel_name!r}"
            )
        for request in matching:
            _send_one(request)
    except Exception as exc:
        logger.exception(
            "notification outbox send failed pk=%s event=%s attempt=%d",
            pk,
            row.event_type,
            row.attempts,
        )
        return _record_failure(pk, row.event_type, row.attempts, exc)
    return _record_success(pk)


def drain_notifications(batch_size=None, now=None):
    """One pass of the drain loop: claim and send until the batch is done.

    Each row is delivered independently, so one unfixable row does not end the
    pass. The pass stops at the first empty claim (one indexed query when idle)
    and never sleeps.
    """
    limit = batch_size or _setting(
        "NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE", DEFAULT_DRAIN_BATCH_SIZE
    )
    counts = {outcome.value: 0 for outcome in DrainOutcome}
    examined = 0
    while examined < limit:
        pk = claim_next_notification(now=now, batch_size=limit)
        if pk is None:
            break
        examined += 1
        counts[_deliver(pk).value] += 1
    # A completed pass -- idle or not -- is the drain's liveness proof
    # (#122 C4): the health probe degrades on a stale stamp even with an
    # empty outbox. Stamped only here, on normal completion, so a pass that
    # raises proves nothing and --status-only (which never calls this)
    # stamps nothing.
    NotificationDrainHeartbeat.stamp(now)
    return DrainResult(examined=examined, **counts)


def outbox_status_counts():
    """How many rows sit in each status, grouped in one query; every status is
    present with a zero so "none" cannot look like "not counted"."""
    counts = dict.fromkeys(NotificationOutbox.Status.values, 0)
    for row in NotificationOutbox.objects.values("status").annotate(total=Count("pk")):
        counts[row["status"]] = row["total"]
    return counts


DeadRetryResult = namedtuple("DeadRetryResult", ["requeued", "expired", "expired_pks"])

# The count is always exact; only the pk list is bounded, because dead-lettering
# a whole batch would otherwise be its own log incident.
DEAD_RETRY_PK_LOG_LIMIT = 20


def retry_dead_notifications(event_type=None):
    """Re-open dead-lettered rows for another attempt (operator retry).

    A row past ``expires_at`` is REFUSED and left DEAD: its payload holds one-time
    token material that the retention window bounds, and an expired link is worse
    than no mail. ``event_type=None`` means every event, not rows whose type is
    NULL.
    """
    now = timezone.now()
    doomed = NotificationOutbox.objects.filter(status=NotificationOutbox.Status.DEAD)
    if event_type is not None:
        doomed = doomed.filter(event_type=event_type)
    # Two queries because they are opposites; ``expires_at`` is NOT NULL, so the
    # buckets are exact complements.
    expired_pks = tuple(doomed.filter(expires_at__lte=now).values_list("pk", flat=True))
    requeued = doomed.filter(expires_at__gt=now).update(
        status=NotificationOutbox.Status.PENDING,
        next_attempt_at=now,
    )
    shown = list(expired_pks[:DEAD_RETRY_PK_LOG_LIMIT])
    listed = ", ".join(str(pk) for pk in shown)
    if len(expired_pks) > len(shown):
        # Its own comma-separated element: "20 (+3 more)" would read as though
        # 20 were annotated.
        listed += f", (+{len(expired_pks) - len(shown)} more)"
    logger.info(
        "notification outbox manual retry re-opened %d dead row(s) event_type=%s; "
        "%d left dead past their retention window, which this retry will not "
        "extend: pks=[%s]",
        requeued,
        event_type or "all",
        len(expired_pks),
        listed,
    )
    return DeadRetryResult(
        requeued=requeued, expired=len(expired_pks), expired_pks=expired_pks
    )
