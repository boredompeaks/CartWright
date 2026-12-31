"""Recorded provider refunds reconciled into the ledger.

A refund delivery can arrive before the payment it belongs to is bound to an
order. Those deliveries are recorded bare (``PaymentEvent``) and this module is
the one place that later reconciles them: the capture writers call
:func:`_reconcile_recorded_refunds` under the order lock once the payment id is
bound, and each recorded refund upserts into the ledger exactly once by the
provider refund id.

Split out of ``orders.webhooks`` so ``orders.inventory`` can reconcile without
importing the webhook module (which imports inventory). ``orders.webhooks``
re-exports these names for existing callers and tests.
"""

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from common import notifications
from common.models import AuditEvent
from common.money import (
    StorageInexactError,
    UnsupportedCurrencyError,
    from_minor_units,
)

from ._deadlock import with_deadlock_retries
from .models import Order, PaymentEvent, Refund
from .refunds import (
    apply_refund_to_payment,
    gateway_refund_key,
    run_refund_booked_hooks,
    transition_refund,
)
from .state import WEBHOOK_REFUND_EVENTS

# Historical channel, kept on purpose: this reconciler moved out of
# orders.webhooks and operators/tests pin that logger name for its warning
# lines. The module is the leaf; the log channel is not renamed by the move.
logger = logging.getLogger("orders.webhooks")


def _store_money(amount_minor_units, currency=None):
    """Provider minor units -> the store's Decimal money, or ``None``.

    Deliberately strict: only a non-negative int is money, because guessing a
    Decimal out of a malformed provider value is how float money starts; a
    refused value still leaves the delivery recorded, just without an amount.
    The provider's own currency decides the scale; a missing currency falls
    back to the store default, a currency with no minor unit is refused rather
    than scaled, and an amount the 2-dp column cannot hold exactly (KWD 1015
    -> 1.015) is refused rather than stored as a different number.
    """
    if isinstance(amount_minor_units, bool) or not isinstance(amount_minor_units, int):
        return None
    if amount_minor_units < 0:
        return None
    if not isinstance(currency, str) or not currency:
        currency = settings.DEFAULT_CURRENCY
    try:
        return from_minor_units(amount_minor_units, currency)
    except (StorageInexactError, UnsupportedCurrencyError):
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


def _says_done(refund_entity):
    """A booking event books only a refund it does not call something else."""
    return refund_entity.get("status") in (None, "processed")


def _currency_matches(order, captured_currency):
    """True only when a present captured currency equals the order's.

    A blank code on either side never matches; ``None`` is the absent answer
    so two blanks cannot compare equal.
    """
    if not captured_currency:
        return None
    return captured_currency == order.currency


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


def _swept_attempt(order, note, amount):
    """The ``reconcile_required`` row a delivery's attempt note names.

    The note is exact identity, so it binds however late the delivery is.
    """
    if note is None:
        return None
    rows = Refund.objects.filter(
        order=order,
        status=Refund.Status.FAILED,
        failure_code=Refund.FailureCode.RECONCILE_REQUIRED,
        gateway_refund_id__isnull=True,
        amount=amount,
    )
    return next((row for row in rows if gateway_refund_key(row) == note), None)


def _upsert_refund(
    *,
    order,
    gateway_refund_id,
    amount,
    event_id,
    adopt_pending=True,
    attempt_note=None,
):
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
    so adoption could only credit it to a later, unrelated request. A swept
    attempt named by ``attempt_note`` is settled in place.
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
        refund = _swept_attempt(order, attempt_note, amount)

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
        transition_refund(created, Refund.Status.PROCESSED, expected_from=None)
        return created

    if (
        refund.status != Refund.Status.PROCESSED
        or refund.gateway_refund_id != gateway_refund_id
    ):
        refund.order = order
        transition_refund(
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
        if not _says_done(entity):
            continue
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
        raw_amount = entity.get("amount")
        amount = _store_money(
            raw_amount,
            entity_currency
            if isinstance(entity_currency, str) and entity_currency
            else order.currency,
        )
        if amount is None:
            if raw_amount is not None:
                # The provider named an amount the (10, 2) column cannot hold
                # exactly at this order's scale (KWD 1015 fils = 1.015).
                # ``recorded.amount`` is only a provisional default-scale
                # figure, never a substitute: booking it would move a
                # different amount (a KWD order can read it as 100x the
                # refund). Terminal and bound, too: an unbound RECORDED row
                # whose provisional amount still looks bindable would be
                # exempted from the payment-event purge forever.
                logger.warning(
                    "Recorded refund %s amount %r cannot be stored exactly in "
                    "%s; not reconciled into the ledger",
                    recorded.event_id,
                    raw_amount,
                    order.currency,
                )
                recorded.order = order
                recorded.outcome = PaymentEvent.Outcome.REFUSED
                recorded.amount = None
                recorded.save(update_fields=["order", "outcome", "amount"])
                AuditEvent.record(
                    AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
                    order=order,
                    detail={
                        "event_id": recorded.event_id,
                        "reason": "storage_inexact_refund",
                        "refund_amount_minor_units": raw_amount,
                        "order_currency": order.currency,
                    },
                )
                continue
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
    ``_reconcile_recorded_refunds``. task: PR299-worker -- the scheduled
    ``drain_recorded_refunds`` (config/settings/scheduling.py) now also replays
    recorded refund events, so a failed callback delays booking instead of
    losing it. The swallow is what protects later callbacks, and
    ``_reconcile_after_commit`` also registers ``robust=True`` so that
    guarantee survives an edit that lets this callback raise.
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

    task: PR299-r5-import -- lives in this leaf, not ``orders.webhooks``, so
    ``orders.inventory`` can schedule it without importing the webhook module
    (the function-level import re-formed the inventory <-> webhooks SCC).
    ``orders.webhooks`` re-exports it for its existing callers.
    """
    if not gateway_payment_id:
        return
    transaction.on_commit(
        lambda: _reconcile_bound_refunds_robust(gateway_payment_id), robust=True
    )
