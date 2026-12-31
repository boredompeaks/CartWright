"""Held-capture auto-refund worker: settle one reserved intent.

Split out of ``orders.held_auto_refund`` (issue #70, plan §4.4) so
``orders.tasks`` can import the worker body at top level without importing
the subscriber module, and the subscriber can enqueue the task without a
function-level import. ``orders.held_auto_refund`` imports ``KEY_PREFIX``,
``REASON`` and ``_key`` back from here for its own remaining uses.
"""

import logging
from datetime import timedelta
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from common.models import AuditEvent
from common.money import quantize_money

from .inventory import with_deadlock_retries
from .models import Order, Refund
from .refunds import (
    RefundGatewayError,
    RefundRefused,
    execute_reserved_refund,
    issue_refund,
)
from .webhooks import _reconcile_recorded_refunds

# Historical channel, kept on purpose: the worker moved out of
# orders.held_auto_refund and operators/tests pin that logger name for its
# critical lines. The module is the worker; the log channel is not renamed
# by the move.
logger = logging.getLogger("orders.held_auto_refund")

REASON = "Held capture auto-refund"
SOURCE = "held_capture_auto_refund"
KEY_PREFIX = "held-capture-"


def _key(order_pk, gateway_payment_id):
    # Deterministic key: same order+payment, any replay or restart.
    return f"{KEY_PREFIX}{order_pk}-{gateway_payment_id}"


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
                key_is_identity=True,
            )
        elif refund.status == Refund.Status.PROCESSED:
            return  # replayed task execution: money already moved once
        elif refund.status == Refund.Status.FAILED:
            if refund.failure_code in (
                # task: PR299-overreserve -- a later refund took this intent's money.
                Refund.FailureCode.SUPERSEDED,
                Refund.FailureCode.RELEASED,
            ):
                return
            if refund.failure_code in (
                Refund.FailureCode.RESERVATION_EXPIRED,
                Refund.FailureCode.SETTLE_OVERDRAWN,  # PR193-delta3 self-heal
                Refund.FailureCode.PROVIDER_REFUSED,  # task: PR193-delta4
                Refund.FailureCode.RECONCILE_REQUIRED,  # possibly moved
            ):
                if refund.failure_code == Refund.FailureCode.PROVIDER_REFUSED:
                    # Devin #299: a partial refund booked after this intent
                    # was reserved can leave it oversized. The provider
                    # refused definitively (no money moved), so reconcile
                    # and narrow the row to the proven balance first.
                    narrowed = with_deadlock_retries(
                        _narrow_refused_intent,
                        refund.pk,
                        order_pk,
                        gateway_payment_id,
                    )
                    if not narrowed:
                        # A competing reservation makes the balance
                        # unprovable; the sweep re-enqueues this row.
                        return
                # #179/#189: verify at the provider, then reopen/settle the
                # same row — never a blind second attempt.
                issue_refund(
                    request,
                    order_id=order_pk,
                    reason=REASON,
                    idempotency_key=key,
                    source=SOURCE,
                    key_is_identity=True,
                    keep_undecided_failed=True,
                )
            else:
                logger.critical(
                    "Held-capture auto-refund refused or failed for order %s "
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


def _narrow_refused_intent(refund_pk, order_pk, gateway_payment_id):
    """Narrow a definitively refused held intent to the proven balance.

    Devin #299 (oversized held refunds): the worker can claim before a
    partial refund delivery is booked, send the stale amount, and be
    refused; retries then reuse the oversized amount and strand the
    remainder. A definitive provider refusal moved no money under this
    row's key, so under the order lock we first book every committed
    recorded refund and then re-point the row at what is actually owed.
    The row-derived provider key is unchanged: it never settled a refund,
    and if the provider did remember the attempt it returns that refund
    instead of paying twice.

    Returns False when another refund reservation is still live: its webhook
    echo can already sit in ``refunded_total`` while the reservation it
    echoes still deducts again, so ``refundable_remaining`` would under-size
    this retry and a settled retry strands the remainder (Devin #299 short
    refund). The row stays FAILED and the 60s sweep re-runs this once the
    competing reservation settles.
    """
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order_pk)
        _reconcile_recorded_refunds(order, gateway_payment_id)
        refund = Refund.objects.select_for_update().get(pk=refund_pk)
        if (
            refund.status != Refund.Status.FAILED
            or refund.failure_code != Refund.FailureCode.PROVIDER_REFUSED
        ):
            return True
        now = timezone.now()
        # task: PR299-legacy-null -- a NULL reserved_until row is "held
        # indefinitely" and the sweep never touches it, so counting it live
        # would defer every narrowing forever. It stops deferring only when it
        # is past the longest possible live claim (the claim lease) and has no
        # gateway attempt evidence: its money still deducts from
        # refundable_remaining below, so the narrowed retry stays
        # conservative. Attempt evidence keeps deferring whatever the age --
        # its provider outcome is unknown until reconciled.
        claim_horizon = now - timedelta(seconds=2 * settings.RAZORPAY_TIMEOUT + 60)
        competing = (
            Refund.objects.filter(order=order, status=Refund.Status.PENDING)
            .exclude(pk=refund.pk)
            .filter(
                Q(reserved_until__gt=now)
                | Q(
                    reserved_until__isnull=True,
                    gateway_attempted_at__isnull=False,
                )
                | Q(
                    reserved_until__isnull=True,
                    gateway_attempted_at__isnull=True,
                    updated_at__gt=claim_horizon,
                )
            )
            .exists()
        )
        if competing:
            logger.info(
                "Held-capture narrowing deferred for order %s (payment %s): "
                "another refund reservation is still live; the sweep retries.",
                order_pk,
                gateway_payment_id,
            )
            return False
        remaining = order.refundable_remaining
        if remaining <= 0 or quantize_money(refund.amount) <= remaining:
            return True
        previous = refund.amount
        refund.amount = remaining
        refund.save(update_fields=["amount"])
        AuditEvent.record(
            "payment.held_refund_narrowed",
            order=order,
            detail={
                "refund_id": refund.pk,
                "previous_amount": str(previous),
                "narrowed_amount": str(remaining),
                "gateway_payment_id": gateway_payment_id,
                "reason": "provider_refused_oversized",
            },
        )
        return True
