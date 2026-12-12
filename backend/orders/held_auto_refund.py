"""Held-capture auto-refund subscriber (#86, PR193-delta1): durable enqueue.

Owner ruling: the after-commit hook makes ZERO provider calls. It only
reserves the keyed PENDING ``Refund`` row (the durable intent, unique on
``(order, idempotency_key)``) and enqueues ``orders.tasks.issue_held_capture_refund``,
which performs the gateway call + settle via the refund seam. Duplicate
emits collapse on the intent row; the worker retries the same row with
the same row-derived provider key. task: PR193-delta2 -- the beat
``reconcile_held_capture_refunds`` only re-enqueues swept-expired intents
(bounded); crashes heal via reservation lapse -> sweep -> #179/#189 reopen.
"""

import logging
from types import SimpleNamespace

from django.conf import settings

from .lifecycle import PAYMENT_CAPTURE_HELD, register_lifecycle_hook
from .models import Refund
from .refunds import (
    RefundGatewayError,
    RefundRefused,
    execute_reserved_refund,
    issue_refund,
    reserve_refund,
)

logger = logging.getLogger(__name__)

REASON = "Held capture auto-refund"
SOURCE = "held_capture_auto_refund"
KEY_PREFIX = "held-capture-"


def _key(order_pk, gateway_payment_id):
    # Deterministic key: same order+payment, any replay or restart.
    return f"{KEY_PREFIX}{order_pk}-{gateway_payment_id}"


def _enqueue(order_pk, gateway_payment_id):
    # Local import: tasks pull celery/ops wiring the ready() path need not.
    from .tasks import issue_held_capture_refund

    issue_held_capture_refund.delay(order_pk, gateway_payment_id)


def _enqueue_safely(order_pk, gateway_payment_id):
    try:
        _enqueue(order_pk, gateway_payment_id)
    except Exception:
        # Intent is durable; reconcile_held_capture_refunds re-enqueues it.
        logger.critical(
            "Held-capture auto-refund enqueue failed for order %s "
            "(payment %s); the reserved intent will be reconciled.",
            order_pk,
            gateway_payment_id,
            exc_info=True,
        )


def auto_refund_held_capture(event):
    if not settings.PAYMENT_HELD_CAPTURE_AUTO_REFUND:
        return
    if event.order_pk is None:
        logger.critical(
            "Held-capture auto-refund: no order pk (payment %s).",
            event.gateway_payment_id,
        )
        return
    key = _key(event.order_pk, event.gateway_payment_id)
    # A swept reservation_expired intent must be verified at the provider
    # before any reopen (#179/#189) — reserve_refund cannot do that DB-only,
    # so hand it straight to the worker's issue_refund branch.
    existing = Refund.objects.filter(
        order_id=event.order_pk, idempotency_key=key
    ).first()
    if (
        existing is not None
        and existing.status == Refund.Status.FAILED
        and existing.failure_code == Refund.FailureCode.RESERVATION_EXPIRED
    ):
        _enqueue_safely(event.order_pk, event.gateway_payment_id)
        return
    try:
        # DB-only durable intent: reserve_refund commits the keyed PENDING
        # row under the order lock. Amount omitted: remaining balance.
        reservation = reserve_refund(
            SimpleNamespace(user=None),
            order_id=event.order_pk,
            reason=REASON,
            idempotency_key=key,
        )
    except ValueError:
        # Row was swept to reservation_expired between pre-check and reserve;
        # the worker's verify-then-reopen branch owns that shape (#179/#189).
        _enqueue_safely(event.order_pk, event.gateway_payment_id)
        return
    except RefundRefused as exc:
        if "already in progress" in exc.message:
            # Benign duplicate emit: the intent row (and its task) exist.
            logger.info(
                "Held-capture auto-refund already in progress for order %s "
                "(payment %s); duplicate emit ignored.",
                event.order_pk,
                event.gateway_payment_id,
            )
            return
        logger.critical(
            "Held-capture auto-refund refused for order %s (payment %s): %s [%s]",
            event.order_pk,
            event.gateway_payment_id,
            exc.message,
            exc.code,
        )
        return
    if reservation.replayed:
        return  # already PROCESSED: nothing to enqueue, no provider call
    _enqueue_safely(event.order_pk, event.gateway_payment_id)


def execute_held_capture_refund(order_pk, gateway_payment_id):
    """Worker body: settle the reserved intent exactly once (PR193-delta1/2).

    task: PR193-delta2 -- the flag gates NEW intents only (hook); a reserved
    intent drains even after flag-off, so held money is never stranded.
    """
    if order_pk is None:
        logger.critical(
            "Held-capture auto-refund: no order pk (payment %s).",
            gateway_payment_id,
        )
        return
    if not gateway_payment_id:
        logger.critical(
            "Held-capture auto-refund: no gateway payment id (order %s).",
            order_pk,
        )
        return
    key = _key(order_pk, gateway_payment_id)
    request = SimpleNamespace(user=None)
    try:
        refund = Refund.objects.filter(order_id=order_pk, idempotency_key=key).first()
        if refund is None:
            issue_refund(
                request,
                order_id=order_pk,
                reason=REASON,
                idempotency_key=key,
                source=SOURCE,
            )
        elif refund.status == Refund.Status.PROCESSED:
            return  # replayed task execution: money already moved once
        elif refund.status == Refund.Status.FAILED:
            if refund.failure_code == Refund.FailureCode.RESERVATION_EXPIRED:
                # #179/#189: verify at the provider, then reopen/settle the
                # same row — never a blind second attempt.
                issue_refund(
                    request,
                    order_id=order_pk,
                    reason=REASON,
                    idempotency_key=key,
                    source=SOURCE,
                )
            else:
                logger.critical(
                    "Held-capture auto-refund provider-refused for order %s "
                    "(payment %s); no auto-retry, operator review required.",
                    order_pk,
                    gateway_payment_id,
                )
        else:
            execute_reserved_refund(request, refund_id=refund.pk, source=SOURCE)
    except RefundRefused as exc:
        logger.critical(
            "Held-capture auto-refund refused for order %s (payment %s): %s [%s]",
            order_pk,
            gateway_payment_id,
            exc.message,
            exc.code,
        )
    except RefundGatewayError as exc:
        logger.critical(
            "Held-capture auto-refund gateway failure for order %s "
            "(payment %s): %s: %s",
            order_pk,
            gateway_payment_id,
            type(exc).__name__,
            exc,
        )


def _held_gateway_id(refund):
    # task: PR193-delta2 -- FULL key match held-capture-{order_pk}-{gateway};
    # prefix lookalikes are staff keys and are never hijacked into this flow.
    key = refund.idempotency_key or ""
    if not key.startswith(KEY_PREFIX):
        return None
    pk_part, sep, gateway = key[len(KEY_PREFIX) :].partition("-")
    if not sep or not gateway or not pk_part.isdigit():
        return None
    if int(pk_part) != refund.order_id:
        return None
    return gateway


def reconcile_held_capture_refunds():
    """Re-enqueue swept held-capture intents only; return the count.

    task: PR193-delta2 -- bounded heal: a live PENDING intent may have a
    worker in the gateway, and a lapsed PENDING is owned by the sweep ->
    FAILED reservation_expired -> #179/#189 verify path. Re-enqueueing
    either shape here renewed reservations forever (ambiguous loop).
    """
    intents = Refund.objects.filter(
        idempotency_key__startswith=KEY_PREFIX,
        status=Refund.Status.FAILED,
        failure_code=Refund.FailureCode.RESERVATION_EXPIRED,
    )
    enqueued = 0
    for refund in intents.order_by("pk"):
        gateway_payment_id = _held_gateway_id(refund)
        if gateway_payment_id is None:
            continue
        try:
            _enqueue(refund.order_id, gateway_payment_id)
        except Exception:
            logger.critical(
                "Held-capture reconcile enqueue failed for refund %s (order %s).",
                refund.pk,
                refund.order_id,
                exc_info=True,
            )
            continue
        enqueued += 1
    return enqueued


def register():
    register_lifecycle_hook(PAYMENT_CAPTURE_HELD, auto_refund_held_capture)
