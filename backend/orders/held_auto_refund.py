"""Held-capture auto-refund subscriber (#86, PR193-delta1): durable enqueue.

Owner ruling: the after-commit hook makes ZERO provider calls. It only
reserves the keyed PENDING ``Refund`` row (the durable intent, unique on
``(order, idempotency_key)``) and enqueues ``orders.tasks.issue_held_capture_refund``,
which performs the gateway call + settle via the refund seam. Duplicate
emits collapse on the intent row; the worker retries the same row with
the same row-derived provider key. PR193 delta: enqueue + exclusive claim;
beat reconcile re-enqueues swept-expired + settle_overdrawn intents and
drives lapsed claimless intents to the sweep/verify path.
"""

import logging
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .lifecycle import PAYMENT_CAPTURE_HELD, register_lifecycle_hook
from .models import Order, Refund
from .refunds import (
    RefundGatewayError,
    RefundRefused,
    _transition_refund,
    execute_reserved_refund,
    issue_refund,
    reserve_refund,
)
from .state import CAPTURED_MONEY_PAYMENT_STATUSES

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


def _reserve_held_intent(order_pk, gateway_payment_id):
    """Reserve the held intent only once the refund ledger is proven current.

    Devin #299 (oversized held refunds): one transaction under the order
    lock books every committed recorded refund for this payment
    (``_reconcile_recorded_refunds``) and only then reserves the remaining
    balance. A partial refund committed while the capture bind was in
    flight is therefore already net when the amount is fixed, and any
    failure (lock timeout, deadlock, reconcile error) rolls the whole thing
    back -- the caller defers and the 60s heal tick retries this same path,
    so an unprovable balance never becomes a reservation.
    """
    # Local import: this module is imported by webhooks' dependency chain.
    from .webhooks import _reconcile_recorded_refunds

    key = _key(order_pk, gateway_payment_id)
    reservation = None
    failure = None
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order_pk)
        _reconcile_recorded_refunds(order, gateway_payment_id)
        try:
            reservation = reserve_refund(
                SimpleNamespace(user=None),
                order_id=order_pk,
                reason=REASON,
                idempotency_key=key,
            )
        except Exception as exc:
            # The bookings above are an improvement even when the reserve is
            # refused or swept: keep them committed, then re-raise so the
            # caller still defers dispatch.
            failure = exc
    if failure is not None:
        raise failure
    return reservation


def _retrying_reserve_held_intent(order_pk, gateway_payment_id):
    """``_reserve_held_intent`` under the money-path deadlock retry."""
    from .inventory import with_deadlock_retries

    return with_deadlock_retries(_reserve_held_intent, order_pk, gateway_payment_id)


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
        and existing.failure_code
        in (
            Refund.FailureCode.RESERVATION_EXPIRED,
            Refund.FailureCode.SETTLE_OVERDRAWN,
            Refund.FailureCode.PROVIDER_REFUSED,  # task: PR193-delta4
            # A possibly-moved attempt: the worker's verify-then-reopen branch
            # fetches the provider before any retry, and the row-derived
            # idempotency key makes the retry unable to move new money.
            Refund.FailureCode.RECONCILE_REQUIRED,
        )
    ):
        _enqueue_safely(event.order_pk, event.gateway_payment_id)
        return
    try:
        # DB-only durable intent: the helper books committed recorded refunds
        # and reserves the keyed PENDING row in one locked transaction.
        # Amount omitted: remaining balance.
        reservation = _retrying_reserve_held_intent(
            event.order_pk, event.gateway_payment_id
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
    except Exception:
        # Dispatch deferral (Devin #299): the balance could not be proven
        # current (lock timeout, reconcile failure, exhausted retries), so
        # nothing is reserved and nothing is sent. The held stamp stays and
        # the 60s heal tick retries this same reconcile-then-reserve path.
        logger.critical(
            "Held-capture auto-refund deferred for order %s (payment %s): "
            "the refund ledger could not be reconciled; the heal tick retries.",
            event.order_pk,
            event.gateway_payment_id,
            exc_info=True,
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
                    from .inventory import with_deadlock_retries

                    with_deadlock_retries(
                        _narrow_refused_intent,
                        refund.pk,
                        order_pk,
                        gateway_payment_id,
                    )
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
    """
    # Local import: this module is imported by webhooks' dependency chain.
    from common.models import AuditEvent
    from common.money import quantize_money

    from .webhooks import _reconcile_recorded_refunds

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order_pk)
        _reconcile_recorded_refunds(order, gateway_payment_id)
        refund = Refund.objects.select_for_update().get(pk=refund_pk)
        if (
            refund.status != Refund.Status.FAILED
            or refund.failure_code != Refund.FailureCode.PROVIDER_REFUSED
        ):
            return
        remaining = order.refundable_remaining
        if remaining <= 0 or quantize_money(refund.amount) <= remaining:
            return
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


def _heal_missing_held_intents():
    """Reserve the held intent for stamped orders whose emit was lost.

    task: PR299-deadlock-fix -- the after-commit emit can be skipped (a
    deadlocked or raising callback drops every callback after it) and a
    redelivery cannot re-emit: an already-captured delivery is a no-op and a
    terminal event replay never re-runs the hook. ``held_for_refund_at`` is
    the bind's retained evidence, so a captured, still-outstanding order
    carrying it with no held-capture intent is exactly a lost intent; the
    deterministic key makes the reserve idempotent against a concurrent emit.
    The flag gates it like any new intent: with auto-refund off the detector
    and an operator own the held money.
    """
    if not settings.PAYMENT_HELD_CAPTURE_AUTO_REFUND:
        return 0
    healed = 0
    orders = (
        Order.objects.filter(
            held_for_refund_at__isnull=False,
            payment_status__in=CAPTURED_MONEY_PAYMENT_STATUSES,
        )
        .exclude(razorpay_payment_id__isnull=True)
        .exclude(razorpay_payment_id="")
        .order_by("pk")
    )
    for order in orders.iterator():
        key = _key(order.pk, order.razorpay_payment_id)
        if Refund.objects.filter(order_id=order.pk, idempotency_key=key).exists():
            continue
        if order.refundable_remaining <= 0:
            continue
        try:
            # Missing-intent recovery reconciles before it reserves: the
            # same locked helper the hook uses, so a partial refund is
            # net before the amount is fixed (Devin #299).
            reservation = _retrying_reserve_held_intent(
                order.pk, order.razorpay_payment_id
            )
        except ValueError:
            continue  # swept between the balance read and the reserve
        except RefundRefused as exc:
            if "already in progress" not in exc.message:
                logger.critical(
                    "Held-capture self-heal refused for order %s: %s [%s]",
                    order.pk,
                    exc.message,
                    exc.code,
                )
            continue
        except Exception:
            # One contended or broken order must not stop the sweep; the next
            # tick retries it.
            logger.critical(
                "Held-capture self-heal failed for order %s.", order.pk, exc_info=True
            )
            continue
        if reservation.replayed:
            continue
        _enqueue_safely(order.pk, order.razorpay_payment_id)
        healed += 1
    return healed


def reconcile_held_capture_refunds():
    """Re-enqueue healable held intents; return the count. PR193-delta3.

    FAILED expired/settle_overdrawn re-enqueue (worker verify-fetches).
    Lapsed PENDING with no claim is driven to FAILED expired here (no
    live worker); a live claim or unexpired PENDING is never touched.
    A stamped held order with no held-capture intent at all is a lost emit
    and gets its intent reserved again (PR299-deadlock-fix).
    """
    now = timezone.now()
    targets = []
    failed = Refund.objects.filter(
        idempotency_key__startswith=KEY_PREFIX,
        status=Refund.Status.FAILED,
        failure_code__in=(
            Refund.FailureCode.RESERVATION_EXPIRED,
            Refund.FailureCode.SETTLE_OVERDRAWN,
            # task: PR193-delta4 -- refused re-create must not strand the
            # held intent; held-key prefix + one enqueue/tick is the bound.
            Refund.FailureCode.PROVIDER_REFUSED,
            # Possibly-moved attempt: the worker fetches the provider first.
            Refund.FailureCode.RECONCILE_REQUIRED,
        ),
    ).order_by("pk")
    targets.extend(failed.values_list("pk", "order_id", "idempotency_key"))
    crashed = Refund.objects.filter(
        idempotency_key__startswith=KEY_PREFIX,
        status=Refund.Status.PENDING,
        claim_token__isnull=True,
        reserved_until__isnull=False,
        reserved_until__lte=now,
    ).order_by("pk")
    for refund in crashed:
        with transaction.atomic():
            locked = (
                Refund.objects.select_for_update()
                .filter(
                    pk=refund.pk,
                    status=Refund.Status.PENDING,
                    claim_token__isnull=True,
                    reserved_until__isnull=False,
                    reserved_until__lte=now,
                )
                .first()
            )
            if locked is None:
                continue
            # Same decision as sweep_refund_reservations: a row whose gateway
            # attempt was committed is not a plain expiry.
            failure_code = (
                Refund.FailureCode.RECONCILE_REQUIRED
                if locked.gateway_attempted_at is not None
                else Refund.FailureCode.RESERVATION_EXPIRED
            )
            updated = _transition_refund(
                locked,
                Refund.Status.FAILED,
                expected_from=Refund.Status.PENDING,
                attestation="sweep",
                failure_code=failure_code,
                reserved_until=None,
                claim_token=None,
                updated_at=now,
            )
        if updated == 1:
            targets.append((refund.pk, refund.order_id, refund.idempotency_key))
    enqueued = 0
    for _pk, order_id, key in targets:
        gateway_payment_id = _held_gateway_id(
            SimpleNamespace(order_id=order_id, idempotency_key=key)
        )
        if gateway_payment_id is None:
            continue
        try:
            _enqueue(order_id, gateway_payment_id)
        except Exception:
            logger.critical(
                "Held-capture reconcile enqueue failed for refund %s (order %s).",
                _pk,
                order_id,
                exc_info=True,
            )
            continue
        enqueued += 1
    return enqueued + _heal_missing_held_intents()


def register():
    register_lifecycle_hook(PAYMENT_CAPTURE_HELD, auto_refund_held_capture)
