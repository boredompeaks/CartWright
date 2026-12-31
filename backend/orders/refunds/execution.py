"""One committed reservation: the gateway call, then settlement."""

from dataclasses import replace

from django.db import DatabaseError, OperationalError, transaction
from django.utils import timezone

import orders.refunds.gateway as gateway
import orders.refunds.outcome as outcome
from common.error_codes import ErrorCode

from .._deadlock import with_deadlock_retries
from ..models import Order, Refund
from ._log import logger
from .attribution import listed_attempt_refund
from .audit import record_refused, record_unknown
from .errors import (
    RefundGatewayError,
    RefundGatewayRefused,
    RefundRecoveryPending,
    RefundRefused,
)
from .fsm import transition_refund
from .gateway import gateway_refund_key


def execute_reservation(reservation, request, *, source, on_settled):
    """Gateway call, then settlement, for one committed PENDING row.

    Shared by the synchronous writer and the worker.

    ``reservation`` must already be committed: the gateway key derives from its
    row, so re-execution presents the same key.
    """
    order = reservation.order
    refund = reservation.refund
    amount = refund.amount
    order_id = order.pk
    settle = {"request": request, "source": source, "on_settled": on_settled}

    # The gateway already holds this row's refund: only ask how it ended.
    if refund.gateway_refund_id:
        try:
            status = outcome.read_gateway_status(refund)
        except RefundGatewayError as exc:
            _hold_unknown(reservation, request, source, exc)
            raise
        return _apply(
            replace(reservation, issued_at_gateway=True),
            refund.gateway_refund_id,
            status,
            **settle,
        )

    # An earlier attempt may have reached the provider, which documents no lifetime
    # for the key that dedupes a resend: ask what it already holds first.
    if refund.gateway_attempted_at is not None:
        try:
            listed = listed_attempt_refund(order, refund)
        except RefundGatewayError as exc:
            _hold_unknown(reservation, request, source, exc)
            raise
        if listed is not None:
            return _apply(
                replace(reservation, issued_at_gateway=True),
                listed.id,
                listed.status,
                **settle,
            )

    # Durable attempt evidence BEFORE the request can leave: if the process dies, the
    # sweep sees a possibly-moved attempt, not an untouched reservation. The
    # conditional update also refuses a row another writer settled or swept.
    # The marker must still be the one read above: otherwise another executor has
    # sent since, and this one's view of earlier sends is out of date.
    sent_at = timezone.now()
    try:
        attempted = Refund.objects.filter(
            pk=refund.pk,
            status=Refund.Status.PENDING,
            gateway_attempted_at=refund.gateway_attempted_at,
        ).update(gateway_attempted_at=sent_at, reconciled_absent_at=None)
    except DatabaseError:
        # task: PR356-r4 -- nothing reached the provider: release the claim, or retries
        # no-op until the lease lapses.
        _release_claim(refund, reservation.claim_token)
        raise
    if attempted != 1:
        _release_claim(refund, reservation.claim_token)
        raise RefundRefused(
            "The refund reservation changed before it was sent; the gateway was not "
            "called. Check the refund, then retry.",
            code="conflict",
            cause=ErrorCode.REQUEST_IN_PROGRESS,
        )

    try:
        # Outside every transaction and lock. The key is derived from the row, so a
        # retry after a lost response cannot pay twice, and it rides as a note so
        # reconciliation can attribute the refund.
        answer = gateway.refund_payment(
            payment_id=order.razorpay_payment_id,
            amount=amount,
            idempotency_key=gateway_refund_key(refund),
            currency=order.currency,
        )
    except RefundGatewayRefused as exc:
        # This except must stay above RefundGatewayError, its base class.
        if not _release_refused(reservation, request, source, sent_at):
            # The refusal answers this send only; another one may have paid.
            _hold_unknown(reservation, request, source, exc)
            raise RefundGatewayError(str(exc)) from exc
        logger.warning(
            "Refund gateway refusal for refund %s (order %s, amount %s): %s",
            refund.pk,
            order_id,
            amount,
            exc,
        )
        raise
    except RefundGatewayError as exc:
        _hold_unknown(reservation, request, source, exc)
        raise

    return _apply(reservation, answer.id, answer.status, **settle)


def _release_refused(reservation, request, source, sent_at):
    """Fail a refused row if the refused send was its only one; else False."""
    refund = reservation.refund
    order = reservation.order
    if refund.gateway_attempted_at is not None:
        return False
    # Released in its own committed transaction, never by rollback.
    with transaction.atomic():
        # Order, then Refund. Locked, so no later send can move the marker before
        # the row is failed.
        Order.objects.select_for_update().get(pk=order.pk)
        if not Refund.objects.select_for_update().filter(
            pk=refund.pk, gateway_attempted_at=sent_at
        ):
            return False
        updated = transition_refund(
            refund,
            Refund.Status.FAILED,
            expected_from=Refund.Status.PENDING,
            failure_code=Refund.FailureCode.PROVIDER_REFUSED,
            reserved_until=None,
            expected_claim_token=reservation.claim_token,
            claim_token=None,
        )
        if updated != 1:
            # This writer owns the only path that should move a PENDING row here:
            # make the divergence loud.
            logger.critical(
                "Refund %s was refused at the gateway but its reservation "
                "was not PENDING when settling FAILED (matched %s rows).",
                refund.pk,
                updated,
            )
        record_refused(request, refund, order, refund.amount, source)
    return True


def _hold_unknown(reservation, request, source, exc):
    """AMBIGUOUS: money may have moved, so the row stays PENDING."""
    refund = reservation.refund
    order = reservation.order
    # Its committed reserved_until blocks a second refund until the sweep.
    held_until = refund.reserved_until
    logger.warning(
        "Refund gateway outcome UNKNOWN for refund %s (order %s, "
        "amount %s): %s. Reservation is held until %s and the row stays "
        "PENDING for reconciliation.",
        refund.pk,
        order.pk,
        refund.amount,
        exc,
        held_until,
    )
    record_unknown(request, refund, order, refund.amount, held_until, source)
    # task: PR193-delta2 -- release only our claim; reserved_until is NOT renewed.
    if reservation.claim_token is not None:
        Refund.objects.filter(pk=refund.pk, claim_token=reservation.claim_token).update(
            claim_token=None, updated_at=timezone.now()
        )


def _apply(reservation, gateway_refund_id, status, *, request, source, on_settled):
    refund = reservation.refund
    try:
        # (#115) Only the local write retries, never the gateway call.
        return with_deadlock_retries(
            outcome.apply_gateway_status,
            reservation,
            gateway_refund_id,
            status,
            request=request,
            source=source,
            on_settled=on_settled,
            attempts=3,
        )
    except OperationalError as exc:
        # The gateway holds the refund and its id is known; only the local write
        # failed. Keep the id so nothing is sent twice, and never report success.
        if not _mark_settle_pending(refund, gateway_refund_id, reservation.claim_token):
            # No marker either: fail loudly rather than retry into a no-op success; the
            # lease and sweep reconcile the attempt.
            raise RefundRecoveryPending(
                f"refund {refund.pk} settled at the gateway "
                f"({gateway_refund_id}) but could not be recorded locally"
            ) from exc
        raise


def _mark_settle_pending(refund, gateway_refund_id, claim_token):
    """Keep the provider id on a PENDING row whose local settle failed.

    The webhook adopts the row by this id and the sweep reads it. If this write
    fails too, claim and lease stay, so the sweep still owns the row.
    """
    try:
        with transaction.atomic():
            updated = Refund.objects.filter(
                pk=refund.pk,
                status=Refund.Status.PENDING,
                claim_token=claim_token,
            ).update(
                gateway_refund_id=gateway_refund_id,
                claim_token=None,
                updated_at=timezone.now(),
            )
    except DatabaseError:
        logger.exception(
            "Refund %s: the gateway settled (%s) but neither the settle nor "
            "the recovery marker could be written; the lease+sweep owns it.",
            refund.pk,
            gateway_refund_id,
        )
        return False
    if updated == 1:
        logger.warning(
            "Refund %s: the gateway settled (%s) but the local settle failed; "
            "kept the provider id on the PENDING row for recovery.",
            refund.pk,
            gateway_refund_id,
        )
    return updated == 1


def _release_claim(refund, claim_token):
    """Release a claim that never reached the provider, best effort.

    task: PR356-r4 -- compare-and-swap, so another writer's claim is untouched.
    """
    if claim_token is None:
        return False
    try:
        with transaction.atomic():
            released = Refund.objects.filter(
                pk=refund.pk, claim_token=claim_token
            ).update(claim_token=None, updated_at=timezone.now())
    except DatabaseError:
        logger.exception(
            "Refund %s: could not release the claim after a failed attempt "
            "evidence write; the lease+sweep owns it.",
            refund.pk,
        )
        return False
    return released == 1
