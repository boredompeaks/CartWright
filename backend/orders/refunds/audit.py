"""The refund audit trail: every write is best effort, in its own savepoint."""

from django.contrib.admin.models import ADDITION
from django.db import transaction

from common.audit import log_api_action
from common.models import AuditEvent

from ._log import logger


def audit_source(surface, request):
    """The AuditEvent source; actorless and unknown surfaces are SYSTEM."""
    actor = getattr(request, "user", None)
    if actor is None or not getattr(actor, "is_authenticated", False):
        return AuditEvent.Source.SYSTEM
    return {
        "api": AuditEvent.Source.API,
        "admin": AuditEvent.Source.ADMIN,
    }.get(str(surface).lower(), AuditEvent.Source.SYSTEM)


def record_reopen_blocked(request, refund, order, detail, source="system"):
    """Trail for a blocked reopen of an expired row."""
    try:
        with transaction.atomic():
            log_api_action(
                request,
                refund,
                ADDITION,
                f"Refund {refund.amount} {order.currency} for order #{order.pk} "
                f"was not reopened from reservation_expired: {detail}.",
            )
    except Exception:
        logger.exception(
            "Failed to record audit trail for blocked refund reopen %s.",
            refund.pk,
        )
    # #186: the audit page reads AuditEvent only, so the LogEntry is mirrored there;
    # separate savepoints keep an audit failure from disturbing the outcome.
    try:
        with transaction.atomic():
            AuditEvent.record(
                "payment.refund_reopen_blocked",
                actor=getattr(request, "user", None),
                order=order,
                detail={
                    "refund_id": refund.pk,
                    "amount": str(refund.amount),
                    "detail": detail,
                },
                source=audit_source(source, request),
            )
    except Exception:
        logger.exception(
            "Failed to record AuditEvent for blocked refund reopen %s.",
            refund.pk,
        )


def record_refused(request, refund, order, amount, source):
    """Trail for a definitive provider refusal."""
    # Savepoints: losing an audit insert must not turn the FAILED row back into a
    # live reservation. #186 mirrors to AuditEvent for the audit page.
    try:
        with transaction.atomic():
            log_api_action(
                request,
                refund,
                ADDITION,
                f"Refund {amount} {order.currency} for order #{order.pk} "
                f"failed at the gateway; the provider refused; "
                f"no money moved.",
            )
    except Exception:
        logger.exception(
            "Failed to record the audit trail for refused refund %s.",
            refund.pk,
        )
    try:
        with transaction.atomic():
            AuditEvent.record(
                "payment.refund_refused",
                actor=getattr(request, "user", None),
                order=order,
                detail={
                    "refund_id": refund.pk,
                    "amount": str(amount),
                    "currency": order.currency,
                    "failure_code": "provider_refused",
                },
                source=audit_source(source, request),
            )
    except Exception:
        logger.exception(
            "Failed to record AuditEvent for refused refund %s.",
            refund.pk,
        )


def record_unknown(request, refund, order, amount, held_until, source):
    """Trail for an ambiguous gateway outcome."""
    # Savepoints: an audit failure must not disturb the held reservation (#186).
    try:
        with transaction.atomic():
            log_api_action(
                request,
                refund,
                ADDITION,
                f"Refund {amount} {order.currency} for order #{order.pk} "
                f"has an unknown gateway outcome; reservation held until "
                f"{held_until} and the row stays PENDING.",
            )
    except Exception:
        logger.exception(
            "Failed to record the audit trail for the unknown-outcome refund %s.",
            refund.pk,
        )
    try:
        with transaction.atomic():
            AuditEvent.record(
                "payment.refund_unknown",
                actor=getattr(request, "user", None),
                order=order,
                detail={
                    "refund_id": refund.pk,
                    "amount": str(amount),
                    "currency": order.currency,
                    "held_until": (str(held_until) if held_until is not None else None),
                },
                source=audit_source(source, request),
            )
    except Exception:
        logger.exception(
            "Failed to record AuditEvent for the unknown-outcome refund %s.",
            refund.pk,
        )


def record_overdrawn(
    request, refund, order, *, amount, gateway_refund_id, available, source
):
    """Trail for money moved that the balance cannot absorb."""
    try:
        with transaction.atomic():
            log_api_action(
                request,
                refund,
                ADDITION,
                f"Refund {amount} {order.currency} for order "
                f"#{order.pk} settled at the gateway "
                f"(gateway refund {gateway_refund_id}) but "
                f"exceeds available {available}; FAILED "
                "settle_overdrawn, operator review required.",
            )
    except Exception:
        logger.exception(
            "Refund %s settle_overdrawn audit could not be written.",
            refund.pk,
        )
    # PR193-delta3: a system actor has no LogEntry user_id.
    try:
        with transaction.atomic():
            AuditEvent.record(
                "payment.settle_overdrawn",
                actor=getattr(request, "user", None),
                order=order,
                detail={
                    "refund_id": refund.pk,
                    "gateway_refund_id": gateway_refund_id,
                    "amount": str(amount),
                    "available": str(available),
                    "failure_code": "settle_overdrawn",
                },
                source=audit_source(source, request),
            )
    except Exception:
        logger.exception(
            "Refund %s settle_overdrawn AuditEvent failed.",
            refund.pk,
        )


def record_settled(request, refund, order, *, amount, gateway_refund_id, source):
    """Trail for one settlement."""
    # A system caller (reconcile, held-capture auto-refund) has no staff actor, so
    # no fake LogEntry; the AuditEvent below still records the money (#186).
    if getattr(request, "user", None) is not None:
        try:
            with transaction.atomic():
                log_api_action(
                    request,
                    refund,
                    ADDITION,
                    f"Refund {amount} {order.currency} ({refund.kind}) issued "
                    f"via {source} for order #{order.id} "
                    f"(gateway refund {gateway_refund_id}).",
                )
        except Exception:
            logger.exception(
                "Refund %s settled (gateway %s) but its audit record could "
                "not be written.",
                refund.pk,
                gateway_refund_id,
            )
    try:
        with transaction.atomic():
            AuditEvent.record(
                AuditEvent.EventType.REFUND_SETTLED,
                actor=getattr(request, "user", None),
                order=order,
                detail={
                    "refund_id": refund.pk,
                    "gateway_refund_id": gateway_refund_id,
                    "amount": str(amount),
                    "currency": order.currency,
                    "kind": refund.kind,
                    "source_surface": source,
                },
                source=audit_source(source, request),
            )
    except Exception:
        logger.exception(
            "Refund %s settled (gateway %s) but its AuditEvent could not be written.",
            refund.pk,
            gateway_refund_id,
        )
