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
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from common.money import quantize_money

from .lifecycle import PAYMENT_CAPTURE_HELD, register_lifecycle_hook
from .models import Order, Refund
from .refunds import (
    RefundGatewayError,
    RefundRefused,
    _transition_refund,
    _unrepresented_reserved_total,
    execute_reserved_refund,
    issue_refund,
    register_refund_booked_hook,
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
    """Reserve the held intent from durable committed state under one lock.

    task: PR299-overreserve -- a partial refund delivery can commit its bare
    event after the bind's in-transaction scan but before this reservation.
    ``reserve_refund`` only counts committed ``Refund`` rows, so the intent
    would be oversized; the provider then refuses it and the row-derived key
    makes every retry reuse that amount, stranding the remainder. Booking the
    recorded refund events under the SAME order lock before reserving makes
    the amount derive from committed state, and the reconcile commits
    atomically with the reservation. A deadlocked attempt retries whole; an
    exhausted one raises before any dispatch, leaving the held stamp for
    ``reconcile_held_capture_refunds`` (which comes back through here).
    """
    from .inventory import with_deadlock_retries
    from .webhooks import _reconcile_recorded_refunds

    def _once():
        with transaction.atomic():
            order = Order.objects.select_for_update().filter(pk=order_pk).first()
            if order is None:
                raise RefundRefused("Order not found", code="not_found")
            _reconcile_recorded_refunds(order, gateway_payment_id)
            # Nested: joins this transaction, and the order row is already
            # ours, so the balance read sees the reconcile's committed work.
            return reserve_refund(
                SimpleNamespace(user=None),
                order_id=order_pk,
                reason=REASON,
                idempotency_key=_key(order_pk, gateway_payment_id),
            )

    try:
        return with_deadlock_retries(_once, attempts=3)
    except (RefundRefused, ValueError):
        # The reconcile rode the refused reservation's transaction and rolled
        # back with it; commit it alone so a booked refund (and the clamp it
        # drives) is not invisible to the next balance read.
        from .recorded_refunds import _reconcile_bound_refunds

        try:
            with_deadlock_retries(_reconcile_bound_refunds, gateway_payment_id)
        except Exception:
            logger.critical(
                "Held-capture reconcile after a refused reservation failed "
                "for order %s (payment %s).",
                order_pk,
                gateway_payment_id,
                exc_info=True,
            )
        raise


def reconcile_held_intent(order):
    """Clamp an untouched held intent to what the order can still refund.

    task: PR299-overreserve -- a partial refund can book after the held
    intent was reserved (its delivery committed after the bind's scan). The
    intent then promises money the order no longer has, and its row-derived
    provider key pins every retry to the oversized amount. Called under the
    order lock from every transaction that books a refund, so no commit
    point holds ``refunded_total + active reservations > captured total``.
    A reservation an attempt may own (claim token or gateway evidence) is
    never rewritten; at zero it is settled ``superseded``, a terminal code
    no sweep re-enqueues.
    """
    now = timezone.now()
    intents = (
        Refund.objects.filter(
            order=order,
            idempotency_key__startswith=KEY_PREFIX,
            status=Refund.Status.PENDING,
            claim_token__isnull=True,
            gateway_attempted_at__isnull=True,
        )
        .filter(Q(reserved_until__isnull=True) | Q(reserved_until__gt=now))
        .order_by("pk")
    )
    changed = 0
    for intent in intents:
        # Pair echo PROCESSED rows with the reservations they represent: an
        # echo and its still-PENDING reservation are one provider money, and
        # deducting both would shrink this intent for money already counted
        # (task: PR299-overreserve2).
        others = _unrepresented_reserved_total(order, exclude_pks={intent.pk}, now=now)
        available = (
            quantize_money(order.total_amount) - Refund.refunded_total(order) - others
        )
        if quantize_money(intent.amount) <= available:
            continue
        if available <= Decimal("0.00"):
            _transition_refund(
                intent,
                Refund.Status.FAILED,
                expected_from=Refund.Status.PENDING,
                failure_code=Refund.FailureCode.SUPERSEDED,
                reserved_until=None,
            )
        else:
            intent.amount = available
            intent.kind = Refund.Kind.FULL
            intent.save(update_fields=["amount", "kind", "updated_at"])
        changed += 1
    return changed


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
        # DB-only durable intent: reserve_refund commits the keyed PENDING
        # row under the order lock. Amount omitted: remaining balance, read
        # after the recorded refunds are booked under that same lock.
        reservation = _reserve_held_intent(event.order_pk, event.gateway_payment_id)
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
            if refund.failure_code == Refund.FailureCode.SUPERSEDED:
                # task: PR299-overreserve -- a later refund took this intent's
                # money; the provider was never called for it.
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
                    from .inventory import with_deadlock_retries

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

    Returns False when another refund reservation is still live: its webhook
    echo can already sit in ``refunded_total`` while the reservation it
    echoes still deducts again, so ``refundable_remaining`` would under-size
    this retry and a settled retry strands the remainder (Devin #299 short
    refund). The row stays FAILED and the 60s sweep re-runs this once the
    competing reservation settles.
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
            # Same committed-state reserve as the live hook: a bare recorded
            # refund must be booked before the healed intent is sized
            # (task: PR299-overreserve).
            reservation = _reserve_held_intent(order.pk, order.razorpay_payment_id)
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
    # The ledger runs this inside every transaction that books a refund,
    # under the order lock; registered here so webhooks never imports this
    # subscriber (task: PR299-overreserve2, import-graph pin).
    register_refund_booked_hook(reconcile_held_intent)
