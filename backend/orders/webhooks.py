"""The payment webhooks family: the server-to-server endpoint Razorpay calls,
so payment truth stops depending on the customer's browser returning.

Signature verification is mandatory and fails closed; every delivery is recorded
exactly once (unique ``event_id`` plus a ``dedup_key`` derived from the signed
payload, #113) before the handler runs in the same commit;
only the state machine writes payment state, with inventory committed through
the shared ``commit_order_sale``; and refund events are recorded AND reconciled
into the refund ledger so an out-of-band provider refund reduces what a later
return may refund instead of being refunded twice."""

import hashlib
import json
import logging
from collections.abc import Callable
from typing import Any, cast

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
    throttle_scope,
)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from common import notifications
from common.audit import is_excluded_field
from common.models import AuditEvent
from common.money import (
    UnsupportedCurrencyError,
    from_minor_units,
    is_exact_minor_units,
    quantize_money,
    to_minor_units,
)
from config.openapi import ERROR_ENVELOPE_REF

from .inventory import (
    CouponUsageExceeded,
    StockUnavailable,
    bind_held_capture,
    commit_order_sale,
    with_deadlock_retries,
)
from .lifecycle import (
    WEBHOOK_RECORDED,
    LifecycleEvent,
    emit,
)
from .maintenance import maintenance_active
from .models import Order, OrderStatusEvent, PaymentEvent, Refund
from .provider import get_provider_adapter
from .refunds import (
    _transition_refund,
    apply_refund_to_payment,
    run_refund_booked_hooks,
)
from .state import (
    CAPTURED_SALE_PAYMENT_STATUSES,
    PAYMENT_CAPTURED,
    PAYMENT_METHOD_COD,
    TRIGGER_PAYMENT_WEBHOOK,
    WEBHOOK_EVENT_CAPTURED,
    WEBHOOK_EVENT_REFUND_DONE,
    WEBHOOK_EVENT_REFUNDED,
    WEBHOOK_REFUND_EVENTS,
    fulfilment_for_status,
    payment_transition_allowed,
    status_for_payment,
    transition_allowed,
)

logger = logging.getLogger(__name__)

# Provider protocol constants, not deployment config: the header names Razorpay
# sends on every webhook delivery.
WEBHOOK_EVENT_ID_HEADER = "X-Razorpay-Event-Id"
WEBHOOK_SIGNATURE_HEADER = "X-Razorpay-Signature"

# Retry bound for the replay insert, matching create_payment's
# PAYMENT_INTENT_ATTEMPTS: a safety net around the constraint, never a
# substitute for it.
PAYMENT_EVENT_INSERT_ATTEMPTS = 3

# The money is already in for these; a second capture event is a duplicate
# delivery of a fact already held. Derived from the state machine (the
# captured closure), never listed here (#66 vocab slice).
CAPTURED_PAYMENT_STATES = CAPTURED_SALE_PAYMENT_STATUSES


def _store_money(amount_minor_units, currency=None):
    """Provider minor units -> the store's Decimal money, or ``None``.

    Deliberately strict: only a non-negative int is money, because guessing a
    Decimal out of a malformed provider value is how float money starts; a
    refused value still leaves the delivery recorded, just without an amount.
    The provider's own currency decides the scale; a missing currency falls
    back to the store default, and a currency with no minor unit is refused
    rather than scaled.
    """
    if isinstance(amount_minor_units, bool) or not isinstance(amount_minor_units, int):
        return None
    if amount_minor_units < 0:
        return None
    if not isinstance(currency, str) or not currency:
        currency = settings.DEFAULT_CURRENCY
    try:
        return from_minor_units(amount_minor_units, currency)
    except UnsupportedCurrencyError:
        return None


def _entity(body, name):
    """The event's named entity object, or ``{}`` when absent/not an object.

    The provider nests each named entity one level down: ``payload.<name>`` is
    an envelope whose ``entity`` member is the object. Reading the envelope as
    the entity leaves every real delivery without an id, amount or currency.
    """
    payload = body.get("payload", {})
    envelope = payload.get(name) if isinstance(payload, dict) else None
    entity = envelope.get("entity") if isinstance(envelope, dict) else None
    return entity if isinstance(entity, dict) else {}  # task: T-20261118-001


# Stored payload (#113): whitelist only what handlers/replay need; the
# audit credential denylist is applied on top.
PAYMENT_EVENT_PAYLOAD_MAX_BYTES = 8192
_STORED_PAYLOAD_STRING_MAX_LENGTH = 200
_STORED_ENTITY_FIELDS = frozenset(
    {
        "amount",
        "captured",
        "created_at",
        "currency",
        "entity",
        "id",
        "order_id",
        "payment_id",
        "status",
    }
)
# Skeleton keeps reconciliation fields first (#147): ids, amount, currency.
_SKELETON_ENTITY_FIELDS = {
    # C4: status must survive the skeleton or a deferred oversized capture
    # could never replay-apply (its entity would read as not-captured).
    "payment": ("id", "order_id", "amount", "currency", "status"),
    "refund": ("id", "payment_id", "amount", "currency"),
    "order": ("id", "amount", "currency"),
}


# #113: contact/free-text keys are dropped at any depth, not just credentials.
_STORED_CONTACT_MARKERS = frozenset(
    {"email", "phone", "mobile", "contact", "address", "note", "name"}
)


def _is_stored_excluded(key):
    if is_excluded_field(key):
        return True
    normalized = "".join(char for char in str(key).lower() if char.isalnum())
    return any(marker in normalized for marker in _STORED_CONTACT_MARKERS)


def _bounded_stored_value(value):
    """One stored value: strings capped, containers recursed/filtered."""
    if isinstance(value, str):
        return value[:_STORED_PAYLOAD_STRING_MAX_LENGTH]
    if isinstance(value, dict):
        return {
            key: _bounded_stored_value(item)
            for key, item in value.items()
            if not _is_stored_excluded(key)
        }
    if isinstance(value, (list, tuple)):
        return [_bounded_stored_value(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:_STORED_PAYLOAD_STRING_MAX_LENGTH]


def _clean_stored_entity(entity, fields=_STORED_ENTITY_FIELDS):
    return {
        key: _bounded_stored_value(entity[key])
        for key in fields
        if key in entity and not _is_stored_excluded(key)
    }


def _minimised_payload(body):
    """Stored copy: whitelisted entity fields, capped at the byte bound."""
    minimised: dict[str, Any] = {}
    event_name = body.get("event")
    if isinstance(event_name, str) and event_name:
        minimised["event"] = event_name[:_STORED_PAYLOAD_STRING_MAX_LENGTH]
    entity_name = body.get("entity")
    if isinstance(entity_name, str) and entity_name:
        minimised["entity"] = entity_name[:_STORED_PAYLOAD_STRING_MAX_LENGTH]

    payload = body.get("payload", {})
    stored_payload = {}
    if isinstance(payload, dict):
        for name in ("payment", "refund", "order"):
            entity = _entity(body, name)
            if entity:
                cleaned = _clean_stored_entity(entity)
                if cleaned:
                    stored_payload[name] = {"entity": cleaned}
        for name, envelope in payload.items():
            if name in ("payment", "refund", "order") or not isinstance(envelope, dict):
                continue
            inner = envelope.get("entity")
            entity = inner if isinstance(inner, dict) else envelope
            cleaned = _clean_stored_entity(entity)
            if cleaned:
                stored_payload[str(name)] = {"entity": cleaned}
    if stored_payload:
        minimised["payload"] = stored_payload

    serialized = json.dumps(minimised, ensure_ascii=False, default=str).encode("utf-8")
    if len(serialized) <= PAYMENT_EVENT_PAYLOAD_MAX_BYTES:
        return minimised

    skeleton: dict[str, Any] = {}
    if "event" in minimised:
        skeleton["event"] = minimised["event"]
    skeleton_payload = {}
    for name, fields in _SKELETON_ENTITY_FIELDS.items():
        entity = stored_payload.get(name, {}).get("entity", {})
        kept: dict[str, Any] = {}
        for field in fields:
            value = entity.get(field)
            if value is None or value == "":
                continue
            if isinstance(value, str):
                kept[field] = value[:100]
            elif (
                type(value) is bool
                or isinstance(value, (dict, list))
                or (isinstance(value, int) and not -(10**18) < value < 10**18)
            ):
                continue
            elif isinstance(value, (int, float)):
                kept[field] = value
        if kept:
            skeleton_payload[name] = {"entity": kept}
    if skeleton_payload:
        skeleton["payload"] = skeleton_payload
    return skeleton


def _dedup_key(body):
    """SHA-256 of event type + provider ids from the signed body (#113)."""
    event_type = str(body.get("event") or "")
    refund = _entity(body, "refund")
    payment = _entity(body, "payment")
    order_entity = _entity(body, "order")
    refund_id = str(refund.get("id") or "")
    refund_payment_id = str(refund.get("payment_id") or "")
    payment_id = str(payment.get("id") or "")
    payment_order_id = str(payment.get("order_id") or "")
    order_id = str(order_entity.get("id") or "")

    # Amount/currency included (#147): an amount-less notice must not block
    # the complete one for the same provider id; payments match refunds here.
    def money_parts(entity):
        amount = entity.get("amount")
        return (
            "" if amount is None else str(amount),
            str(entity.get("currency") or ""),
        )

    if refund_id:
        parts = (event_type, "refund", refund_id, refund_payment_id) + money_parts(
            refund
        )
    elif payment_id:
        parts = (event_type, "payment", payment_id, payment_order_id) + money_parts(
            payment
        )
    elif payment_order_id:
        parts = (event_type, "payment-order", payment_order_id) + money_parts(payment)
    elif refund_payment_id:
        parts = (event_type, "refund-payment", refund_payment_id) + money_parts(refund)
    elif order_id:
        parts = (event_type, "order", order_id) + money_parts(order_entity)
    else:
        canonical = json.dumps(
            _minimised_payload(body),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        parts = (
            event_type,
            "body",
            hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        )
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _currency_matches(order, captured_currency):
    """True only when a present captured currency equals the order's.

    A blank code on either side never matches; ``None`` is the absent answer
    so two blanks cannot compare equal.
    """
    if not captured_currency:
        return None
    return captured_currency == order.currency


def _signature_matches(raw_body, provided):
    """True when ``provided`` is the HMAC-SHA256 hex digest of the raw body.

    Delegates to the configured provider adapter (P1); the comparison itself
    (constant-time, length-checked before it, verbatim) lives in
    ``orders.provider.RazorpayAdapter.verify_webhook_signature``.
    """
    return get_provider_adapter().verify_webhook_signature(raw_body, provided)


# The delivery id is attacker-controlled until the signature proves otherwise,
# so only a bounded prefix reaches the trail.
REJECTED_DELIVERY_ID_MAX_LENGTH = 64


def _record_signature_rejection(request):
    """Write the one redacted row for an unsigned or invalid-signature delivery.

    The caller is unauthenticated, so the row holds a fixed reason and a
    truncated delivery id only -- never the signature header, the raw body, the
    secret, or a customer payload. A replay of the same delivery id is the same
    denial, so an existing row is not duplicated. The sink is best-effort: this
    path must answer 400 whether the trail is up or not. task: T-20261119-010
    """
    delivery_id = (request.headers.get(WEBHOOK_EVENT_ID_HEADER) or "").strip()
    delivery_id = delivery_id[:REJECTED_DELIVERY_ID_MAX_LENGTH]
    detail = {"reason": "signature_missing_or_invalid"}
    if delivery_id:
        detail["event_id"] = delivery_id
    try:
        if (
            delivery_id
            and AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.PAYMENT_SIGNATURE_REJECTED,
                detail__event_id=delivery_id,
            ).exists()
        ):
            return
        AuditEvent.record(
            AuditEvent.EventType.PAYMENT_SIGNATURE_REJECTED,
            detail=detail,
        )
    except Exception:
        # The log line names no header, body, or secret value either.
        logger.exception("Payment webhook signature rejection audit write failed")


def _fits(value, field_name):
    """True when ``value`` fits the ``PaymentEvent`` column it is written to.

    SQLite ignores a VARCHAR width and Postgres enforces it, so an unbounded
    provider string is a silent success in development and a 500 on this
    unauthenticated money endpoint in production. The bound is read off the
    column, so it cannot drift from the schema.
    """
    return len(value) <= PaymentEvent._meta.get_field(field_name).max_length


def _stored_reference(value):
    """The provider payment reference as this store can store it.

    A reference that does not fit the column becomes the empty reference (the
    model's "named no payment") rather than truncated: a truncated id is a
    plausible-looking reference that reconciles against nothing.
    """
    return value if _fits(value, "gateway_payment_id") else ""


def _paid_at_or_now(order):
    """The captured-at instant, written once.

    task: T-20261206-002
    Keeps the ``or`` out of the two capture writers' control-flow count while
    preserving the or-guard that never moves an existing timestamp.
    """
    return order.paid_at or timezone.now()


def _apply_captured(event, body):
    """Reconcile a captured payment onto its order; return the outcome.

    Every refusal still records the event (the caller commits it): an unknown
    order, a mismatched reference, a wrong amount or an undeclared edge are all
    facts reconciliation needs, and none may move money.
    """
    payment = _entity(body, "payment")
    gateway_payment_id = str(payment.get("id") or "")
    gateway_order_id = str(payment.get("order_id") or "")
    currency = payment.get("currency")
    captured_currency = currency if isinstance(currency, str) else ""
    amount = _store_money(payment.get("amount"), captured_currency)
    # "captured" maps to a status in the table; cast keeps a future ``None``
    # flowing into transition_allowed's refusal rather than changing runtime.
    target_status = cast(str, status_for_payment(PAYMENT_CAPTURED))
    # An oversized reference is refused like any other unbindable one, keeping
    # no reference rather than a truncated one.
    oversized_reference = not _fits(gateway_payment_id, "gateway_payment_id")

    event.gateway_payment_id = _stored_reference(gateway_payment_id)
    event.amount = amount

    if (
        not gateway_order_id
        or not gateway_payment_id
        or amount is None
        or oversized_reference
    ):
        logger.warning(
            "Payment webhook %s: malformed capture payload (order %r, "
            "payment %r); nothing applied",
            event.event_id,
            gateway_order_id,
            gateway_payment_id[:16],
        )
        AuditEvent.record(
            AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
            detail={
                "event_id": event.event_id,
                "gateway_order_id": gateway_order_id,
                "gateway_payment_id": gateway_payment_id,
                "reason": "malformed capture payload",
            },
        )
        return PaymentEvent.Outcome.REFUSED

    with transaction.atomic():
        # The Order lock is the concurrency authority: this delivery and a
        # simultaneous callback verify serialize on it, so the "already
        # captured" question below is answered against committed state.
        order = (
            Order.objects.select_for_update()
            .filter(razorpay_order_id=gateway_order_id)
            .first()
        )
        event.order = order

        if order is None:
            logger.warning(
                "Payment webhook %s: no order is bound to gateway order %s; "
                "nothing applied",
                event.event_id,
                gateway_order_id,
            )
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_ORDER_NOT_FOUND,
                detail={
                    "event_id": event.event_id,
                    "gateway_order_id": gateway_order_id,
                    "gateway_payment_id": gateway_payment_id,
                },
            )
            return PaymentEvent.Outcome.REFUSED

        if (
            order.razorpay_payment_id
            and order.razorpay_payment_id != gateway_payment_id
        ):
            # The order is already bound to a DIFFERENT gateway payment, so the
            # payload does not get to say what this order's money was.
            logger.warning(
                "Payment webhook %s: order %s is bound to gateway payment %s, "
                "not %s; nothing applied",
                event.event_id,
                order.id,
                order.razorpay_payment_id,
                gateway_payment_id,
            )
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                order=order,
                detail={
                    "event_id": event.event_id,
                    "claimed_razorpay_payment_id": gateway_payment_id,
                    "razorpay_payment_id": order.razorpay_payment_id,
                },
            )
            return PaymentEvent.Outcome.REFUSED

        # task: T-20261118-001
        if not _currency_matches(order, captured_currency):
            # The amount alone does not identify the money: the same numeric
            # total in another currency is a different debt, and a missing
            # code on either side cannot be reconciled. Refused like any other
            # reference that does not name this order's money.
            logger.warning(
                "Payment webhook %s: captured currency %r does not match order "
                "%s currency %r; nothing applied",
                event.event_id,
                captured_currency,
                order.id,
                order.currency,
            )
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                order=order,
                detail={
                    "event_id": event.event_id,
                    "captured_currency": captured_currency,
                    "order_currency": order.currency,
                },
            )
            return PaymentEvent.Outcome.REFUSED

        # C4: the event type alone does not prove capture — the payment
        # entity itself must say "captured" (authorized/failed/etc. move no
        # sale and commit no stock).
        entity_status = payment.get("status")
        if entity_status != PAYMENT_CAPTURED:
            logger.warning(
                "Payment webhook %s: payment entity status %r is not "
                "'captured' for order %s; nothing applied",
                event.event_id,
                entity_status,
                order.id,
            )
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                order=order,
                detail={
                    "event_id": event.event_id,
                    "entity_status": entity_status,
                    "expected_status": PAYMENT_CAPTURED,
                },
            )
            return PaymentEvent.Outcome.REFUSED

        # Compare the raw provider integer, not the 2-dp stored amount: a
        # three-decimal capture of 1015 rounds to 1.02 and would otherwise
        # pass for an order totaling 1.02. A fractional zero-decimal total
        # has no exact provider amount at all, so it cannot be captured.
        expected_minor_units = None
        if is_exact_minor_units(order.total_amount, order.currency):
            expected_minor_units = to_minor_units(order.total_amount, order.currency)
        if (
            expected_minor_units is None
            or payment.get("amount") != expected_minor_units
        ):
            # Captured money that is not this order's money is the one number
            # this endpoint must never reconcile: the amount is the tie.
            logger.warning(
                "Payment webhook %s: captured %s does not match order %s "
                "total %s; nothing applied",
                event.event_id,
                amount,
                order.id,
                quantize_money(order.total_amount),
            )
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                order=order,
                detail={
                    "event_id": event.event_id,
                    "captured_amount": str(amount),
                    "order_total": str(quantize_money(order.total_amount)),
                },
            )
            return PaymentEvent.Outcome.REFUSED

        if order.payment_status in CAPTURED_PAYMENT_STATES:
            # Idempotent no-op: the unique event_id handles the true replay,
            # this handles the duplicate FACT (callback, or another event id).
            logger.info(
                "Payment webhook %s: order %s is already %s; nothing applied",
                event.event_id,
                order.id,
                order.payment_status,
            )
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_ALREADY_PROCESSED,
                order=order,
                detail={
                    "event_id": event.event_id,
                    "razorpay_payment_id": gateway_payment_id,
                    "payment_status": order.payment_status,
                },
            )
            # The capture fact is a duplicate, but a refund recorded before
            # any capture bound this payment may still be unreconciled.
            _reconcile_recorded_refunds(order, gateway_payment_id)
            _reconcile_after_commit(gateway_payment_id)
            return PaymentEvent.Outcome.REFUSED

        if not transition_allowed(order.status, target_status) or (
            not payment_transition_allowed(order.payment_status, PAYMENT_CAPTURED)
        ):
            # Both machine gates, asked rather than restated; a cancelled or
            # already advanced order is out of scope for a capture. #86 S2/G4:
            # every gate above has already proved this is this order's
            # captured money (gateway order id, exact amount/currency,
            # captured entity, no different payment bound), so where the
            # payment dimension itself may still move to captured the money
            # is bound held-for-refund exactly like the stock/coupon refusal
            # sites below: visible, refundable through the seam, and the
            # order status does not move. A COD-money row declares no
            # captured edge and the seam refuses COD outright, so it keeps
            # the log-only refusal and its gateway-side detector alert.
            logger.warning(
                "Payment webhook %s: order %s cannot be captured from "
                "status %s / payment %s; nothing applied",
                event.event_id,
                order.id,
                order.status,
                order.payment_status,
            )
            if (
                order.payment_method != PAYMENT_METHOD_COD
                and payment_transition_allowed(order.payment_status, PAYMENT_CAPTURED)
                # A closed store defers writes (Devin #299), and a deferred
                # capture must not stay queued on a terminal order
                # (Devin #199-1 pin), so under maintenance this branch keeps
                # the plain refusal: the gateway-side held detector reports
                # the money until an operator acts after reopening.
                and not maintenance_active()
            ):
                AuditEvent.record(
                    AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                    order=order,
                    detail={
                        "event_id": event.event_id,
                        "razorpay_payment_id": gateway_payment_id,
                        "order_status": order.status,
                        "payment_status": order.payment_status,
                        "reason": "capture_transition_refused",
                        "settlement": "held_for_refund",
                    },
                )
                bind_held_capture(
                    order,
                    gateway_payment_id=gateway_payment_id,
                    amount_minor=payment.get("amount"),
                    source="webhook_transition_refused",
                )
            return PaymentEvent.Outcome.REFUSED

        if maintenance_active():
            # Maintenance stops new money movement, not the record of money
            # the provider has already captured. Every validation above has
            # passed; the event row, its payload and the bound order are the
            # durable queue, and reconciliation replays this same handler
            # once the store reopens.
            logger.info(
                "Payment webhook %s: order %s capture deferred while the "
                "store is in maintenance; recorded for reconciliation",
                event.event_id,
                order.id,
            )
            return PaymentEvent.Outcome.RECORDED

        previous_status = order.status
        # The sale belongs to orders.inventory, shared with the customer
        # callback, and runs BEFORE the capture state is written: the service's
        # idempotency guard IS the payment dimension, so writing "captured"
        # first would make this call skip its own sale.
        try:
            with_deadlock_retries(commit_order_sale, order)
        except StockUnavailable as unavailable:
            # task: GH-105/T3 — the gateway already captured this money, so
            # bind it held-for-refund exactly like the coupon handler below:
            # an unbound pending order hides a real charge and can never
            # pass reserve_refund. No sale is committed (no stock moved,
            # fulfilment stays pending); the payment is refundable only.
            logger.info(
                "Payment webhook %s: order %s has no stock for product %s "
                "(requested %s, available %s); the capture is held for "
                "refund and nothing was sold",
                event.event_id,
                order.id,
                unavailable.product_id,
                unavailable.requested,
                unavailable.available,
            )
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_STOCK_CONFLICT,
                order=order,
                detail={
                    "event_id": event.event_id,
                    "product_id": unavailable.product_id,
                    "requested": unavailable.requested,
                    "available": unavailable.available,
                    "settlement": "held_for_refund",
                },
            )
            bind_held_capture(
                order,
                gateway_payment_id=gateway_payment_id,
                amount_minor=payment.get("amount"),
                source="webhook_stock",
            )
            return PaymentEvent.Outcome.REFUSED
        except CouponUsageExceeded as exceeded:
            # The checkout hold is the admission gate; this capture bypassed
            # or outlived it. Refuse before the increment so the counter can
            # never pass the limit.
            #
            # task: T-20261206-002 — the provider has already captured the
            # money, so leaving the order's payment dimension ``pending``
            # with no payment reference would hide a real charge and make
            # the callback's verify look like a second payment. Record the
            # capture as HELD: the payment is real and refundable through
            # the existing refund seam, while fulfilment stays pending and
            # no stock/coupon sale is committed. The order is deliberately
            # not confirmed: an over-limit coupon is not a sale.
            logger.info(
                "Payment webhook %s: order %s coupon %s is at its usage "
                "limit (%s/%s); the capture is held for refund and nothing "
                "was sold",
                event.event_id,
                order.id,
                exceeded.coupon_id,
                exceeded.used_count,
                exceeded.usage_limit,
            )
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_COUPON_INVALID,
                order=order,
                detail={
                    "event_id": event.event_id,
                    "coupon_id": exceeded.coupon_id,
                    "reason": "usage_limit_reached",
                    "settlement": "held_for_refund",
                    "used_count": exceeded.used_count,
                    "usage_limit": exceeded.usage_limit,
                },
            )
            # task: T-20261210-006 — binding this payment is what a refund
            # recorded before capture was waiting for; bind_held_capture
            # reconciles it here, inside the order transaction.
            bind_held_capture(
                order,
                gateway_payment_id=gateway_payment_id,
                amount_minor=payment.get("amount"),
                source="webhook_coupon",
            )
            return PaymentEvent.Outcome.REFUSED

        order.status = target_status
        order.fulfilment_status = fulfilment_for_status(target_status)
        order.payment_status = PAYMENT_CAPTURED
        # Binding the reference makes the next delivery and callback verify
        # reconcile against this same payment.
        order.razorpay_payment_id = gateway_payment_id
        order.paid_at = _paid_at_or_now(order)
        order.razorpay_order_minor_units = payment.get("amount")
        order.save(
            update_fields=[
                "status",
                "fulfilment_status",
                "payment_status",
                "razorpay_payment_id",
                "paid_at",
                "razorpay_order_minor_units",
            ]
        )

        OrderStatusEvent.objects.create(
            order=order,
            from_status=previous_status,
            to_status=order.status,
            actor=None,
            trigger=TRIGGER_PAYMENT_WEBHOOK,
        )
        AuditEvent.record(
            AuditEvent.EventType.PAYMENT_VERIFIED,
            order=order,
            detail={
                "event_id": event.event_id,
                "razorpay_order_id": gateway_order_id,
                "razorpay_payment_id": gateway_payment_id,
            },
        )
        AuditEvent.record(
            AuditEvent.EventType.ORDER_PAID,
            order=order,
            detail={
                "event_id": event.event_id,
                "total_amount": str(order.total_amount),
            },
        )
        # Same notification the customer-callback writer queues, durably
        # (issue #110 R2): intent first, dedup collapses the second enqueue,
        # a failed enqueue replays instead of breaking the capture.
        notifications.enqueue_durable(
            AuditEvent.EventType.ORDER_PAID,
            {"order": order},
        )
        # Binding this payment id is what stranded early refund deliveries
        # were waiting for: reconcile them into the ledger now, inside the
        # capture transaction, so the refundable balance is already true
        # when the next writer (a return approval) reads it.
        _reconcile_recorded_refunds(order, gateway_payment_id)
        _reconcile_after_commit(gateway_payment_id)

    return PaymentEvent.Outcome.APPLIED


def _bindable_refund(gateway_payment_id, gateway_refund_id, amount):
    """Whether a refund entity carries everything a ledger row needs.

    The payment reference binds the refund to an order, the provider's refund
    id is the idempotent upsert key, and the amount must be real money. The
    provider id must fit its column: SQLite would accept an oversized one
    and Postgres would 500, so it is refused here like any other reference.
    """
    if not gateway_payment_id or amount is None:
        return False
    if not gateway_refund_id:
        return False
    return (
        len(gateway_refund_id) <= Refund._meta.get_field("gateway_refund_id").max_length
    )


def _upsert_refund(*, order, gateway_refund_id, amount, event_id, adopt_pending=True):
    """Record the provider's refund against ``order`` exactly once.

    The provider refund id is the idempotency key. A repeat delivery (even
    under a different webhook event id) finds the row and changes nothing.
    If the refund belongs to an in-flight local attempt, that PENDING
    reservation is adopted rather than duplicated: the gateway call has
    already been made, so the reservation is the same money, not a second
    refund. Otherwise a PROCESSED row is created for the out-of-band refund
    the provider reports.

    ``adopt_pending=False`` (the early-refund reconciliation path) skips
    the amount match entirely: a refund recorded before the payment was
    bound predates every reservation that exists at reconciliation time,
    so adoption could only credit it to a later, unrelated request.
    """
    refund = Refund.objects.filter(gateway_refund_id=gateway_refund_id).first()
    if refund is not None and refund.order_id != order.id:
        # A provider refund id is globally unique; a delivery that names a
        # different order is a reconciliation conflict, not a second refund.
        logger.critical(
            "Refund webhook event %s: gateway refund %s is already recorded "
            "against order %s, not order %s; no second row written.",
            event_id,
            gateway_refund_id,
            refund.order_id,
            order.id,
        )
        return None

    if refund is None and adopt_pending:
        # Adopt the local reservation this delivery echoes. The seam writes
        # its PENDING row before calling the provider, so the webhook can
        # arrive before the gateway response; matching the amount keeps one
        # row and one deduction from refundable_remaining.
        refund = (
            Refund.objects.filter(
                order=order,
                status=Refund.Status.PENDING,
                gateway_refund_id__isnull=True,
                amount=amount,
            )
            .order_by("created_at", "id")
            .first()
        )
        if refund is not None:
            refund.gateway_refund_id = gateway_refund_id

    if refund is None:
        remaining = order.refundable_remaining
        kind = Refund.Kind.PARTIAL
        if amount >= remaining:
            kind = Refund.Kind.FULL
        created = Refund(
            order=order,
            amount=amount,
            reason=(
                f"Provider refund {gateway_refund_id} reported by "
                f"webhook event {event_id}"
            ),
            kind=kind,
            gateway_refund_id=gateway_refund_id,
        )
        _transition_refund(created, Refund.Status.PROCESSED, expected_from=None)
        return created

    if (
        refund.status != Refund.Status.PROCESSED
        or refund.gateway_refund_id != gateway_refund_id
    ):
        _transition_refund(
            refund,
            Refund.Status.PROCESSED,
            expected_from=refund.status,
            attestation=(
                None if refund.status == Refund.Status.PENDING else "force_settle"
            ),
            gateway_refund_id=gateway_refund_id,
            reserved_until=None,
            failure_code=None,
        )
    return refund


def _reconcile_recorded_refunds(order, gateway_payment_id):
    """Apply provider refunds recorded before this payment was bound.

    A refund delivery that arrives before capture cannot find its order by
    payment id and is recorded bare; the capture writers bind the payment
    id but never revisit those rows, so the refund would stay invisible to
    the ledger and a later approval would ask the provider for money it
    already returned. Called under the order lock once capture binds the
    payment: every recorded refund delivery for it upserts its ledger row
    (idempotently, by provider refund id) and the payment dimension moves
    once for whatever was reconciled.
    """
    recorded_events = PaymentEvent.objects.filter(
        event_type__in=WEBHOOK_REFUND_EVENTS,
        gateway_payment_id=gateway_payment_id,
        outcome=PaymentEvent.Outcome.RECORDED,
    ).order_by("id")
    reconciled = False
    for recorded in recorded_events:
        entity = _entity(recorded.payload, "refund")
        provider_refund_id = str(entity.get("id") or "")
        # PR162-delta1: an unbound refund recorded at the default scale when
        # its entity omits currency; the payload keeps raw minor units and
        # the order's currency is knowable only here, so rescale from it.
        entity_currency = entity.get("currency")
        if (
            isinstance(entity_currency, str)
            and entity_currency
            and not _currency_matches(order, entity_currency)
        ):
            # C6 mirror: a present-but-wrong currency never books (see
            # _apply_refunded); absent currency keeps the order-scale rescale.
            logger.warning(
                "Recorded refund %s currency %r does not match order %s "
                "currency %r; not reconciled into the ledger",
                recorded.event_id,
                entity_currency,
                order.id,
                order.currency,
            )
            # #186 A2: audit like the direct path (_apply_refunded) and
            # mark the recorded event terminal REFUSED bound to this order,
            # so a later bind does not re-process and re-log it. The amount
            # is re-stored at the payload currency, as the direct path does.
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                order=order,
                detail={
                    "event_id": recorded.event_id,
                    "refund_currency": entity_currency,
                    "order_currency": order.currency,
                },
            )
            recorded.order = order
            recorded.outcome = PaymentEvent.Outcome.REFUSED
            payload_amount = _store_money(entity.get("amount"), entity_currency)
            if payload_amount is not None:
                recorded.amount = payload_amount
            recorded.save(update_fields=["order", "outcome", "amount"])
            continue
        amount = _store_money(
            entity.get("amount"),
            entity_currency
            if isinstance(entity_currency, str) and entity_currency
            else order.currency,
        )
        if amount is None:
            amount = recorded.amount
        if not _bindable_refund(gateway_payment_id, provider_refund_id, amount):
            continue
        refund_row = _upsert_refund(
            order=order,
            gateway_refund_id=provider_refund_id,
            amount=amount,
            event_id=recorded.event_id,
            adopt_pending=False,
        )
        if refund_row is None:
            continue
        # Issue #110 (Devin #194): early-recorded refunds mail once their
        # payment binds; gateway-id occurrence dedups vs the seam/webhook.
        notifications.enqueue_durable(
            AuditEvent.EventType.REFUND_SETTLED,
            {
                "order": order,
                "refund_amount": f"{refund_row.amount} {order.currency}",
            },
            occurrence=provider_refund_id,
        )
        reconciled = True
        # #186 A2: a reconciled early refund is applied, not still-recorded,
        # so later binds do not re-upsert and re-enqueue it. The amount is
        # the order-scale recalculation above (the stored amount may be at
        # the default scale when the entity omitted currency).
        recorded.order = order
        recorded.outcome = PaymentEvent.Outcome.APPLIED
        recorded.amount = amount
        recorded.save(update_fields=["order", "outcome", "amount"])
    if reconciled:
        payment_fields = apply_refund_to_payment(order, now=timezone.now())
        if payment_fields:
            order.save(update_fields=payment_fields)
        # task: PR299-overreserve -- booking a refund can invalidate a held
        # intent reserved before it committed; subscribers reconcile it
        # before this lock is released so no commit point holds
        # refunded_total + reservations above the captured total.
        run_refund_booked_hooks(order)


def _reconcile_bound_refunds(gateway_payment_id):
    """Reconcile recorded refunds for a payment in its own transaction.

    Runnable from ``transaction.on_commit``: after a commit there is no
    surrounding transaction or order lock, so this opens both and reads the
    committed state the in-transaction reconcile could not see. Returns
    whether an order is bound to the payment (the drain counts unbound
    deliveries as waiting, not booked).
    """
    if not gateway_payment_id:
        return False
    with transaction.atomic():
        order = (
            Order.objects.select_for_update()
            .filter(razorpay_payment_id=gateway_payment_id)
            .first()
        )
        if order is None:
            return False
        _reconcile_recorded_refunds(order, gateway_payment_id)
        return True


def _reconcile_bound_refunds_robust(gateway_payment_id):
    """Post-commit reconcile that cannot drop callbacks registered after it.

    task: PR299-deadlock-fix -- Django runs ``on_commit`` callbacks
    sequentially and a raising callback discards the rest; the held-capture
    emit is registered beside this one, and losing it strands captured money.
    A refund replay locks PaymentEvent then Order, the reverse of this
    callback, so a deadlock is retried like every other money-path deadlock;
    whatever still fails is logged, never raised.

    task: PR299-delta4 -- the residual is accepted, not hidden: the refund
    event row is already committed with its payload, so the next capture
    delivery for the payment reconciles it through
    ``_reconcile_recorded_refunds``. Nothing scheduled replays refund events
    (``orders.replay`` drains captures only), so an order that never sees
    another capture keeps an overstated balance until a durable refund-event
    reconciler lands; the PR risks record that later slice. The swallow is
    what protects later callbacks, and ``_reconcile_after_commit`` also
    registers ``robust=True`` so that guarantee survives an edit that lets
    this callback raise.
    """
    try:
        with_deadlock_retries(_reconcile_bound_refunds, gateway_payment_id)
    except Exception:
        logger.critical(
            "Post-commit refund reconcile failed for payment %s; the refund "
            "event stays recorded for the next capture delivery to reconcile.",
            gateway_payment_id,
            exc_info=True,
        )


def _reconcile_after_commit(gateway_payment_id):
    """Schedule a post-commit reconcile of a payment's recorded refunds.

    The in-transaction reconcile runs under the bind's order lock, but a
    refund delivery that has looked up its order (not bound yet) keeps its
    event row uncommitted; if it commits after that reconcile, its refund is
    left bare and no capture write ever revisits it (Devin #299). The refund
    delivery schedules this same callback after its own commit, so whichever
    of the bind and the refund commits last reconciles against the other's
    committed row -- and a redelivery of either event heals what a crash
    between commit and callback would leave.

    Registered ``robust``: if this callback ever raises, Django logs it and
    still runs every callback registered after it.
    """
    if not gateway_payment_id:
        return
    transaction.on_commit(
        lambda: _reconcile_bound_refunds_robust(gateway_payment_id), robust=True
    )


def _apply_refunded(event, body):
    """Record a provider refund and move the order's refund dimension.

    A delivery here is the refund seam's echo, an out-of-band refund or an
    operator action at the provider. The provider refund id makes the local
    row an idempotent upsert, and the order's payment dimension moves through
    the same helper the refund writer uses, so an out-of-band refund is
    visible to ``refundable_remaining`` and a later return approval refunds
    only the true remainder. Duplicate deliveries and the seam's own PENDING
    reservation collapse onto the one row. Other refund-adjacent events with
    no bindable refund stay recorded only.
    """
    refund = _entity(body, "refund")
    gateway_payment_id = str(refund.get("payment_id") or "")
    gateway_refund_id = str(refund.get("id") or "")

    event.gateway_payment_id = _stored_reference(gateway_payment_id)
    refund_currency = refund.get("currency")
    payload_currency = refund_currency if isinstance(refund_currency, str) else ""

    event.amount = _store_money(refund.get("amount"), payload_currency)
    if not _bindable_refund(event.gateway_payment_id, gateway_refund_id, event.amount):
        # Nothing to bind the refund to; recorded, moved nothing.
        return PaymentEvent.Outcome.RECORDED

    with transaction.atomic():
        order = (
            Order.objects.select_for_update()
            .filter(razorpay_payment_id=gateway_payment_id)
            .first()
        )
        event.order = order
        # The bound order's currency is authoritative: the refund entity may
        # omit it, and the store default is not necessarily the order's.
        # task: T-20261210-003
        event.amount = _store_money(
            refund.get("amount"),
            order.currency if order is not None else payload_currency,
        )
        if not _bindable_refund(
            event.gateway_payment_id, gateway_refund_id, event.amount
        ):
            return PaymentEvent.Outcome.RECORDED
        if order is None:
            logger.warning(
                "Refund webhook %s: no order is bound to payment %s; "
                "refund %s recorded without a ledger row.",
                event.event_id,
                gateway_payment_id,
                gateway_refund_id,
            )
            # A capture bind may be racing this delivery: it can commit after
            # this lookup but before this event commits, and its reconcile
            # then cannot see the uncommitted row. Reconcile once committed;
            # the bind schedules the same callback, so the last commit sees
            # the other side (Devin #299).
            _reconcile_after_commit(event.gateway_payment_id)
            return PaymentEvent.Outcome.RECORDED

        # C6 (mirror of the capture currency gate): a present entity
        # currency that is not the order's is a different debt — REFUSED
        # recorded, no ledger write. An absent currency keeps the
        # bound-order-currency rescale above (the entity may omit it).
        if payload_currency and not _currency_matches(order, payload_currency):
            event.amount = _store_money(refund.get("amount"), payload_currency)
            logger.warning(
                "Refund webhook %s: refund currency %r does not match order "
                "%s currency %r; nothing booked",
                event.event_id,
                payload_currency,
                order.id,
                order.currency,
            )
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                order=order,
                detail={
                    "event_id": event.event_id,
                    "refund_currency": payload_currency,
                    "order_currency": order.currency,
                },
            )
            return PaymentEvent.Outcome.REFUSED

        # #168: never adopt the local PENDING reservation here; it stays
        # PENDING for the seam's own settle (which coalesces this echo).
        refund_row = _upsert_refund(
            order=order,
            gateway_refund_id=gateway_refund_id,
            amount=event.amount,
            event_id=event.event_id,
            adopt_pending=False,
        )
        if refund_row is None:
            return PaymentEvent.Outcome.RECORDED

        payment_fields = apply_refund_to_payment(order, now=timezone.now())
        if payment_fields:
            order.save(update_fields=payment_fields)
        # task: PR299-overreserve -- the booked refund may have consumed money
        # an active held intent already promised; subscribers clamp it under
        # this order lock.
        run_refund_booked_hooks(order)
        # Issue #110 (Devin #194): webhook-recorded refunds mail too; the
        # gateway id occurrence dedups against the seam's own settlement.
        notifications.enqueue_durable(
            AuditEvent.EventType.REFUND_SETTLED,
            {
                "order": order,
                "refund_amount": f"{refund_row.amount} {order.currency}",
            },
            occurrence=gateway_refund_id,
        )
        logger.info(
            "Refund webhook %s: recorded refund %s (%s) against order %s.",
            event.event_id,
            gateway_refund_id,
            event.amount,
            order.id,
        )

    return PaymentEvent.Outcome.RECORDED


# The handler registry (P3): event type -> handler(event, body) -> Outcome.
# Core owns the insert+apply transaction, dedup_key and replay, so a handler
# must return an Outcome, must not mint its own dedup identity, and must be
# total or return REFUSED: raising rolls back the whole delivery (the
# PaymentEvent row included), so the provider redelivers and a fixed handler
# can then succeed.
WEBHOOK_HANDLERS: dict[str, Callable[..., Any]] = {}


def register_webhook_handler(event_type, handler):
    """Register ``handler`` for ``event_type`` (see the contract above)."""
    WEBHOOK_HANDLERS[event_type] = handler


register_webhook_handler(WEBHOOK_EVENT_CAPTURED, _apply_captured)
register_webhook_handler(WEBHOOK_EVENT_REFUNDED, _apply_refunded)
register_webhook_handler(WEBHOOK_EVENT_REFUND_DONE, _apply_refunded)

# Snapshot of the core registrations at import: orders.E003 compares the live
# registry against this, so re-registering a core type (displacing its
# builtin) fails the boot check even though the type stays present.
_CORE_WEBHOOK_HANDLERS = dict(WEBHOOK_HANDLERS)


def _apply_event(event, body):
    """Dispatch a delivery to its handler; return the recorded outcome."""
    handler = WEBHOOK_HANDLERS.get(event.event_type)
    if handler is None:
        # Genuine, recorded, unhandled: discarding a delivery the provider
        # considers real would make this table an incomplete record.
        logger.info(
            "Payment webhook %s: event type %r has no handler; recorded only",
            event.event_id,
            event.event_type,
        )
        return PaymentEvent.Outcome.RECORDED
    return handler(event, body)


def replay_recorded_event(event):
    """Apply one durably recorded delivery; return its outcome.

    The queue-and-reconcile counterpart of the maintenance gate: a capture
    recorded while the store was closed keeps its payload and is replayed
    through the same idempotent handler when the store reopens. Locks the
    event row so two reconcilers cannot drain one delivery twice; an event
    already applied or refused is left as it is. The stored payload is the
    authority, so the caller supplies none.
    """
    heal_payment_id = ""
    with transaction.atomic():
        locked = PaymentEvent.objects.select_for_update().get(pk=event.pk)
        if locked.outcome != PaymentEvent.Outcome.RECORDED:
            # A redelivery of a terminal capture is still the provider's
            # durable evidence that this payment was captured: heal a refund
            # recorded bare while the bind was in flight (Devin #299). Done
            # below, after this event row lock is released.
            if locked.event_type == WEBHOOK_EVENT_CAPTURED:
                heal_payment_id = locked.gateway_payment_id
        else:
            payload = locked.payload
            if locked.event_type == WEBHOOK_EVENT_CAPTURED:
                # Pre-C4 skeleton payloads (oversized deliveries stored before
                # status joined _SKELETON_ENTITY_FIELDS) carry no entity status.
                # They were signature-verified and passed every other capture
                # gate before the maintenance deferral, so on REPLAY ONLY a
                # missing status reads as the captured it was validated as; a
                # live delivery without status still refuses in _apply_captured.
                entity = _entity(payload, "payment")
                if entity and "status" not in entity:
                    payload = {
                        **payload,
                        "payload": {
                            **payload.get("payload", {}),
                            "payment": {
                                **payload["payload"]["payment"],
                                "entity": {**entity, "status": "captured"},
                            },
                        },
                    }
            locked.outcome = _apply_event(locked, payload)
            locked.save(
                update_fields=["outcome", "order", "amount", "gateway_payment_id"]
            )
    if heal_payment_id:
        _reconcile_bound_refunds(heal_payment_id)
    return locked.outcome


_RAZORPAY_WEBHOOK_REQUEST = inline_serializer(
    name="RazorpayWebhookRequest",
    fields={
        "event": serializers.CharField(
            required=False,
            help_text="Provider event type, e.g. a payment-captured or refund event.",
        ),
        "entity": serializers.CharField(required=False),
        "payload": serializers.DictField(
            required=False,
            help_text="Provider entities keyed by name; each entity with "
            "id, amount (minor units) and currency is reconciled under "
            "the signature.",
        ),
    },
)
_RAZORPAY_WEBHOOK_RESPONSE = inline_serializer(
    name="RazorpayWebhookResponse",
    fields={
        "status": serializers.CharField(),
        "event_id": serializers.CharField(),
        "event_type": serializers.CharField(required=False),
        "outcome": serializers.CharField(required=False),
    },
)


@extend_schema(
    request=_RAZORPAY_WEBHOOK_REQUEST,
    auth=[],
    parameters=[
        OpenApiParameter(
            name=WEBHOOK_SIGNATURE_HEADER,
            type=str,
            location=OpenApiParameter.HEADER,
            required=True,
            description="HMAC-SHA256 signature over the raw body; the "
            "webhook's only credential.",
        ),
        OpenApiParameter(
            name=WEBHOOK_EVENT_ID_HEADER,
            type=str,
            location=OpenApiParameter.HEADER,
            required=True,
            description="Provider delivery id, recorded as the delivery label.",
        ),
    ],
    responses={
        200: _RAZORPAY_WEBHOOK_RESPONSE,
        400: ERROR_ENVELOPE_REF,
        503: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
@permission_classes([AllowAny])
# Server-to-server: the gateway sends no session cookie or bearer token, so this
# opts out of the credential chain (and the session-only CSRF gate) but is
# deliberately NOT exempt from signature verification, its credential instead.
@authentication_classes([])
@throttle_scope("webhook")
def razorpay_webhook(request):
    """POST /api/v1/webhooks/razorpay/ - a signed payment event delivery.

    Answers 200 for every delivery recorded (applied, refused, recorded only or
    a replay) so the provider stops retrying; 400 for one it will never accept;
    503 while no webhook secret is configured.
    """
    # The RAW body, before anything parses it: DRF marks request.data access as
    # having consumed the stream, and the signature covers the exact bytes.
    raw_body = request.body

    secret = getattr(settings, "RAZORPAY_WEBHOOK_SECRET", "")
    if not secret:
        # Fail closed: with no secret no signature could be valid, so 503 (a
        # deployment error) shows a failing endpoint rather than a quiet one
        # that loses money.
        logger.error(
            "Payment webhook received but RAZORPAY_WEBHOOK_SECRET is not "
            "configured; refusing event %s",
            request.headers.get(WEBHOOK_EVENT_ID_HEADER),
        )
        return Response(
            {"error": "Webhook signature verification is not configured"},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    provided_signature = request.headers.get(WEBHOOK_SIGNATURE_HEADER)
    if not provided_signature or not _signature_matches(raw_body, provided_signature):
        # One uniform 400; the redacted row lands before the answer, never the
        # caller's signature, body, or secret. task: T-20261119-010
        logger.warning(
            "Payment webhook rejected: %s header missing or invalid (event %s)",
            WEBHOOK_SIGNATURE_HEADER,
            request.headers.get(WEBHOOK_EVENT_ID_HEADER),
        )
        _record_signature_rejection(request)
        return Response(
            {"error": "Invalid webhook signature"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    event_id = (request.headers.get(WEBHOOK_EVENT_ID_HEADER) or "").strip()
    if not event_id:
        # The header is still required as the row's delivery label, but it is
        # unsigned and never the sole replay defence: dedup_key (below) is
        # derived from the signed payload.
        logger.warning(
            "Payment webhook rejected: %s header missing", WEBHOOK_EVENT_ID_HEADER
        )
        return Response(
            {"error": "Invalid webhook event"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        # A valid signature over bytes that are not JSON: 400 tells the provider
        # not to retry a delivery this store can never read.
        logger.warning("Payment webhook %s: body is not valid JSON", event_id)
        return Response(
            {"error": "Invalid webhook payload"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not isinstance(body, dict):
        logger.warning(
            "Payment webhook %s: body is JSON but not an event object", event_id
        )
        return Response(
            {"error": "Invalid webhook payload"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    event_type = str(body.get("event") or "")

    if not _fits(event_id, "event_id") or not _fits(event_type, "event_type"):
        # Refused rather than truncated: event_id is the replay key and a
        # truncated event_type names an event never received; bounding against
        # the column widths keeps SQLite and Postgres identical.
        logger.warning(
            "Payment webhook rejected: event id or event type exceeds the "
            "stored width (event id %s chars, event type %s chars)",
            len(event_id),
            len(event_type),
        )
        return Response(
            {"error": "Invalid webhook event"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # #113: dedup from the signed body, not the unsigned header; the
    # handler still reads the verified body, only the minimised copy is stored.
    dedup_key = _dedup_key(body)
    stored_payload = _minimised_payload(body)

    for attempt in range(PAYMENT_EVENT_INSERT_ATTEMPTS):
        try:
            # The insert IS the replay defence, inside the same transaction as
            # the effect: a second delivery violates the unique constraint and
            # the block rolls back.
            with transaction.atomic():
                event = PaymentEvent.objects.create(
                    event_id=event_id,
                    dedup_key=dedup_key,
                    event_type=event_type,
                    payload=stored_payload,
                )
                event.outcome = _apply_event(event, body)
                event.save(
                    update_fields=["outcome", "order", "amount", "gateway_payment_id"]
                )
                emit(
                    WEBHOOK_RECORDED,
                    LifecycleEvent(
                        WEBHOOK_RECORDED,
                        event.order_id,
                        event.gateway_payment_id or None,
                        None,
                        event.event_type,
                    ),
                )
                return Response(
                    {
                        "status": "ok",
                        "event_id": event.event_id,
                        "event_type": event.event_type,
                        "outcome": event.outcome,
                    },
                    status=status.HTTP_200_OK,
                )
        except IntegrityError:
            existing = (
                PaymentEvent.objects.filter(event_id=event_id).first()
                or PaymentEvent.objects.filter(dedup_key=dedup_key).first()
            )
            if existing is not None:
                # A redelivery may be the retry that drains a capture
                # recorded while maintenance was on. The replay is
                # idempotent, so an already-applied or refused row keeps
                # its outcome and no second order write lands.
                outcome = replay_recorded_event(existing)
                logger.info(
                    "Payment webhook %s: replay of an already-recorded event (%s)",
                    event_id,
                    outcome,
                )
                return Response(
                    {"status": "duplicate", "event_id": event_id},
                    status=status.HTTP_200_OK,
                )
            if attempt == PAYMENT_EVENT_INSERT_ATTEMPTS - 1:
                # A collision on some OTHER constraint is not a replay: let it
                # surface as a 500 so the provider retries. Also the loop's last
                # turn, so it cannot fall through to an implicit None.
                logger.exception(
                    "Payment webhook %s: could not be recorded",
                    event_id,
                )
                raise
