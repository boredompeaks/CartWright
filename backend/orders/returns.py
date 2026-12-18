"""The return lifecycle's write seam and its side-effect hooks.

The admin change form is the only writer of ``ReturnRequest.status``, but
the side effects of a move must not live in the admin: a future event
layer should be able to observe a return transition without touching the
admin, and the approval refund must not be an admin detail. Both go through
:func:`transition_return`, which runs registered hooks around one save.

Hooks are deliberately tiny and explicit:

* ``before_save`` hooks run before the status is written and may mutate the
  :class:`ReturnTransition` (the approval hook attaches the refund it
  issued). Raising refuses the transition, so a failed refund leaves the
  return where it was.
* ``after_save`` hooks run once the status is committed and are log-only:
  one failing observer cannot undo a move that already happened.

A hook may be registered for one target status or for ``None`` (every
status). The registry is the extension point a future event layer replaces
or joins without moving the call sites.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from common import notifications
from common.models import AuditEvent
from common.money import (
    DEFAULT_CURRENCY_EXPONENT,
    StorageInexactError,
    currency_exponent,
    is_exact_minor_units,
    quantize_for_storage,
    quantize_money,
)
from common.permissions import user_has_capability

from .models import (
    Order,
    OrderItem,
    Refund,
    ReturnRequest,
    ReturnRequestLine,
    ReturnStatus,
    return_transition_allowed,
)
from .refunds import RefundGatewayError, RefundRefused, _echo_candidate, issue_refund
from .state import CAPTURED_MONEY_PAYMENT_STATUSES
from .tax import refund_tax_share

logger = logging.getLogger("orders.returns")

# Issue #110 R1: customer milestones worth mail (approved = accepted,
# received = goods in warehouse); inspected/closed add noise only.
RETURN_NOTIFICATION_EVENTS = {
    ReturnStatus.APPROVED: AuditEvent.EventType.RETURN_APPROVED,
    ReturnStatus.RECEIVED: AuditEvent.EventType.RETURN_RECEIVED,
}


class ReturnTransitionRefused(Exception):
    """A transition hook refused the move; its message is operator-facing."""


@dataclass
class ReturnTransition:
    """One return status move, handed to hooks. ``refund`` is the seam's
    one mutation channel today: the approval hook fills it in and
    :func:`transition_return` persists it with the new status."""

    return_request: ReturnRequest
    from_status: str
    to_status: str
    request: object | None = None
    actor: object | None = None
    refund: Refund | None = None


TransitionHook = Callable[[ReturnTransition], None]

# Phase -> target status -> hooks. A ``None`` key receives every status.
_HOOKS: dict[str, dict[str | None, list[TransitionHook]]] = {
    "before_save": {},
    "after_save": {},
}


def register_transition_hook(to_status, hook, *, phase="before_save"):
    """Register ``hook`` for a target status (or ``None`` for every move).

    ``phase`` is ``before_save`` (may refuse/mutate) or ``after_save``
    (log-only). Registration is idempotent per (phase, status, hook) so
    an import-time registration cannot double-run.
    """
    if phase not in _HOOKS:
        raise ValueError(f"Unknown transition hook phase: {phase!r}")
    hooks = _HOOKS[phase].setdefault(to_status, [])
    if hook not in hooks:
        hooks.append(hook)


def hooks_for(to_status, *, phase="before_save"):
    """The hooks a move to ``to_status`` runs, in registration order."""
    return (
        *_HOOKS[phase].get(None, ()),
        *_HOOKS[phase].get(to_status, ()),
    )


def has_transition_hooks(to_status, *, phase="before_save"):
    """Whether a move to ``to_status`` has any hook in ``phase``."""
    return bool(hooks_for(to_status, phase=phase))


def _run_after_save(transition):
    """Observers run after the move; a failing one is logged, never raised."""
    for hook in hooks_for(transition.to_status, phase="after_save"):
        try:
            hook(transition)
        except Exception:
            logger.exception(
                "Return transition after-save hook failed: return %s %s->%s",
                transition.return_request.pk,
                transition.from_status,
                transition.to_status,
            )


def _require_legal_edge(return_pk, stored, from_status, to_status):
    """Refuse a stale or illegal move before any hook can move money.

    The stored check stops a form that was valid when rendered but whose
    row has since been decided. The edge check stops the subtler race
    where that decision lands between the caller's validation and this
    read, leaving ``stored == from_status`` for an edge the machine no
    longer permits (``rejected -> approved``): running the approval hook
    first would refund a return that can never move, then fail the save.
    """
    if stored != from_status:
        raise ReturnTransitionRefused(
            f"Return request #{return_pk} was already moved "
            f"from '{from_status}'; reload it and try again."
        )
    if not return_transition_allowed(from_status, to_status):
        raise ReturnTransitionRefused(
            f"Return request #{return_pk} cannot move "
            f"from '{from_status}' to '{to_status}'; reload it and "
            "try again."
        )


def _log_concurrent_refund(return_pk, status, refund_id):
    """Record the committed link left by a refund that lost a race.

    The link is committed before this is called; the log is the operator's
    signal that a refund landed after a different decision won the row.
    """
    if refund_id is None:
        return
    logger.critical(
        "Return %s moved to '%s' while refund %s was in "
        "flight; the refund is linked but the decision was "
        "not overwritten.",
        return_pk,
        status,
        refund_id,
    )


def transition_return(request, return_request, *, from_status, to_status):
    """Move ``return_request`` to ``to_status`` through the hook seam.

    The status is written in one short atomic block that re-checks the
    stored status under the row lock, so a concurrent decision cannot be
    overwritten by a stale form. Hooks run OUTSIDE that lock: the approval
    hook calls a payment gateway, and no network call may hold the row.
    """
    if from_status == to_status:
        # A self-save is not a transition: no hooks and, crucially, no
        # write from a potentially stale form instance. Saving it could
        # overwrite the refund link another operator just committed, so
        # return the persisted row unchanged.
        with transaction.atomic():
            locked = ReturnRequest.objects.select_for_update().get(pk=return_request.pk)
            if locked.status != from_status:
                raise ReturnTransitionRefused(
                    f"Return request #{return_request.pk} was already moved "
                    f"from '{from_status}'; reload it and try again."
                )
        if to_status == ReturnStatus.APPROVED:
            # Re-saving an APPROVED return re-drives its stranded refund
            # (approval hook runs only on the REQUESTED edge); outside the
            # row lock so the gateway call never parks it.
            try:
                redrive_approved_return_refund(locked, request=request)
            except (RefundGatewayError, RefundRefused) as exc:
                raise _refund_failure_refusal(
                    locked.pk, action="re-driven", exc=exc
                ) from exc
            locked.refresh_from_db()
        return locked

    transition = ReturnTransition(
        return_request=return_request,
        from_status=from_status,
        to_status=to_status,
        request=request,
        actor=getattr(request, "user", None),
    )

    # Fail fast before any gateway call if the row already moved or the
    # edge itself is no longer legal from the stored status.
    with transaction.atomic():
        stored = (
            ReturnRequest.objects.select_for_update()
            .filter(pk=return_request.pk)
            .values_list("status", flat=True)
            .first()
        )
        _require_legal_edge(return_request.pk, stored, from_status, to_status)

    for hook in hooks_for(to_status, phase="before_save"):
        hook(transition)

    concurrent_status = None
    linked_refund_id = None
    with transaction.atomic():
        locked = ReturnRequest.objects.select_for_update().get(pk=return_request.pk)
        if locked.status != from_status:
            # A decision landed while the hook was running. The hook's
            # external effect (if any) is already committed, so it must
            # be loud rather than silently overwrite the other decision.
            # If the hook moved money, keep the link on the row: a
            # rejected return that was refunded must still show where
            # the money went. The link is written here but the exception
            # is raised AFTER this atomic block commits: raising from
            # inside it would roll the link back and leave the refund
            # unlinked, exactly the double-spend the link prevents.
            concurrent_status = locked.status
            if transition.refund is not None and locked.refund_id is None:
                locked.refund = transition.refund
                locked.save(update_fields=["refund", "updated_at"])
                linked_refund_id = transition.refund.pk
        else:
            if transition.refund is not None:
                locked.refund = transition.refund
            if (
                transition.return_request.received_at is not None
                and locked.received_at is None
            ):
                # The ->received hook's stamp, persisted with the move it
                # belongs to. A stamp already committed on the row always
                # wins: received_at is immutable once set.
                locked.received_at = transition.return_request.received_at
            locked.status = to_status
            locked.save()
            transition.return_request = locked
            # Issue #110 R1/R2: durable intent inside this same transaction;
            # a failed enqueue replays and can never refuse the move.
            _event = RETURN_NOTIFICATION_EVENTS.get(to_status)
            if _event is not None:
                notifications.enqueue_durable(
                    _event, {"order": locked.order, "return_request": locked}
                )

    if concurrent_status is not None:
        _log_concurrent_refund(return_request.pk, concurrent_status, linked_refund_id)
        raise ReturnTransitionRefused(
            f"Return request #{return_request.pk} was decided "
            "concurrently; reload it before trying again."
        )

    _run_after_save(transition)
    return locked


def _refund_key(return_request):
    """The stable operator-action id for a return's one refund."""
    return f"return-request-{return_request.pk}"


def ensure_refund_capability(actor, return_request):
    """Refuse an approval refund when ``actor`` may not issue refunds.

    This lives at the refund seam, not only in the admin, so a caller that
    reaches the approval hook through any future entry point cannot spend
    money without the capability. Superusers keep the admin's usual
    bypass.
    """
    allowed = actor is not None and (
        getattr(actor, "is_superuser", False)
        or user_has_capability(actor, "refunds.create")
    )
    if allowed:
        return
    raise ReturnTransitionRefused(
        f"Return request #{return_request.pk} cannot be approved: issuing "
        "its refund requires the 'refunds.create' capability."
    )


def refund_due_for_return(return_request):
    """Whether approval must go through the refund seam.

    An existing keyed refund always goes through the seam: PROCESSED is
    replayed and linked, PENDING is refused as still in progress, and
    FAILED is retried. A PENDING reservation is NOT money refunded, so it
    must not qualify the return for a no-refund approval just because it
    holds the whole remaining balance. With no existing attempt, the
    shortcut is only for orders the seam has nothing to move: uncaptured
    money, or a balance already fully refunded elsewhere.
    """
    if return_request.refund_id is not None:
        return False

    # PR182-delta3: resolve the keyed attempt first; its own row can cap the
    # computed amount to zero, which must not become a no-refund approval.
    order = Order.objects.get(pk=return_request.order_id)
    settled = quantize_money(order.total_amount) - Refund.refunded_total(order)
    existing = (
        Refund.objects.filter(order=order, idempotency_key=_refund_key(return_request))
        .order_by("-created_at", "-id")
        .first()
    )
    if existing is not None:
        if existing.status == Refund.Status.FAILED:
            # Retry while money remains — or when a reservation_expired
            # attempt has a recovery candidate (its webhook echo already
            # consumed the settled balance). Without a candidate the
            # balance gate would refuse forever, so a fully-refunded-elsewhere
            # order keeps the no-refund approval path (delta3).
            if settled > 0:
                return True
            if (
                existing.failure_code == Refund.FailureCode.RECONCILE_REQUIRED
                and existing.reconciled_absent_at is None
            ):
                # A possibly-moved attempt is never approved as "no refund
                # due": the seam verifies it at the provider first. A
                # verified-absent attempt is resolved - at zero settled
                # balance the return keeps the no-refund approval path.
                return True
            return (
                existing.failure_code == Refund.FailureCode.RESERVATION_EXPIRED
                and _echo_candidate(order, existing) is not None
            )
        return True

    # Eligibility and settled balance decide "no money due" BEFORE the
    # computed gross is exactness-checked: an uncaptured (COD) order or a
    # balance already fully refunded elsewhere approves without a refund
    # even when the gross would be inexact in the order currency (the
    # seam is never asked, so no exactness question arises). Only money
    # actually due can be refused for inexactness.
    if order.payment_status not in CAPTURED_MONEY_PAYMENT_STATUSES:
        return False
    if settled <= 0:
        return False

    # Zero-priced lines owe no money; the seam refuses a zero amount, so
    # approval takes the no-refund path instead of dead-ending requested.
    lines_amount = refund_amount_for_return(return_request)
    return not (lines_amount is not None and lines_amount == 0)


def _exact_return_amount(gross, currency):
    """Quantize a computed return gross for ``currency``, or refuse it.

    Mirrors the refund seam's parse rule: exact in the currency's minor
    units and in (10, 2) storage, or refused before any money moves. A
    2-dp currency keeps the existing HALF_EVEN allocation rounding (the
    discount pro-rata above can land between paise); non-2-dp currencies
    get no rounding. Zero gross stays zero: callers treat it as no money
    due, and the seam is never asked for it.
    """
    if currency is None:
        return quantize_money(gross)
    code = str(currency).strip().upper()
    exponent = currency_exponent(currency)
    if exponent is None:
        raise RefundRefused(
            f"Return refund currency {code} has no minor unit", code="invalid"
        )
    if exponent != DEFAULT_CURRENCY_EXPONENT and not is_exact_minor_units(
        gross, currency
    ):
        raise RefundRefused(
            f"Return refund of {gross} {code} is not an exact number "
            f"of {code} minor units",
            code="invalid",
        )
    try:
        return quantize_for_storage(gross, currency)
    except StorageInexactError:
        raise RefundRefused(
            f"Return refund of {gross} {code} is not exactly representable "
            "in the store's 2-decimal money columns",
            code="invalid",
        ) from None


def refund_amount_for_return(return_request):
    """The explicit refund amount the recorded lines ask for, or ``None``.

    ``None`` keeps the seam's remaining-balance rule, and is the answer for
    a legacy return with no lines and for a full return (every ordered
    quantity coming back, in this return or cumulatively across the
    order's non-rejected returns - the completing return sweeps the
    remaining balance, so per-return rounding of the discount allocation
    can neither overrun the balance on the last split return nor strand
    a rounding remainder): in those cases the remaining balance IS the
    return's money, shipping and discount netting included. A partial
    return instead asks for its lines at their frozen unit prices -
    ``quantity_returned`` x ``order_item.price`` per line - with the
    order's frozen coupon discount allocated pro-rata across the
    merchandise subtotal: unit snapshots carry no discount allocation, so
    a gross sum on a discounted order could exceed what the customer
    paid and dead-end approval at the seam's balance gate. The seam
    still validates the amount against the refundable balance; nothing
    here copies its money rules. A partial return of zero-priced lines
    asks for ``0.00``, which callers treat as no money due (the seam
    refuses zero amounts outright). A computed gross that is not exact
    in both the order currency's minor units and (10, 2) storage raises
    :class:`RefundRefused` instead of returning an amount: the approval
    hook surfaces it and no money moves.
    """
    lines = list(return_request.lines.select_related("order_item"))
    if not lines:
        return None
    by_item = {line.order_item_id: line for line in lines}
    order_items = list(
        OrderItem.objects.filter(order_id=return_request.order_id).values_list(
            "pk", "quantity", "subtotal"
        )
    )
    prior_by_item = {
        row["order_item_id"]: row["total"]
        for row in (
            ReturnRequestLine.objects.filter(
                return_request__order_id=return_request.order_id,
            )
            .exclude(return_request_id=return_request.pk)
            .exclude(return_request__status=ReturnStatus.REJECTED)
            .values("order_item_id")
            .annotate(total=Sum("quantity_returned"))
        )
    }
    if order_items and all(
        prior_by_item.get(item_pk, 0)
        + (by_item[item_pk].quantity_returned if item_pk in by_item else 0)
        >= quantity
        for item_pk, quantity, _subtotal in order_items
    ):
        return None
    gross = sum(
        (line.quantity_returned * line.order_item.price for line in lines),
        Decimal("0.00"),
    )
    merchandise = sum(
        (subtotal for _pk, _quantity, subtotal in order_items), Decimal("0.00")
    )
    order = Order.objects.filter(pk=return_request.order_id).first()
    discount = order.discount_amount if order is not None else Decimal("0.00")
    if merchandise > 0:
        gross = gross * (merchandise - discount) / merchandise
    if order is not None:
        # Tax is allocated from the frozen snapshot only (never re-quoted):
        # an exclusive component is additional to the line value above, an
        # inclusive one is already inside it.
        gross += refund_tax_share(order=order, lines=lines, prior_by_item=prior_by_item)
    amount = _exact_return_amount(gross, order.currency if order is not None else None)
    if order is None:
        return amount
    # PR182-delta2/delta3: cap at settled balance; pending holds block at the seam.
    settled = quantize_money(order.total_amount) - Refund.refunded_total(order)
    return min(amount, max(settled, Decimal("0.00")))


def issue_refund_for_return(return_request, *, request):
    """Refund a return through the refund seam.

    The amount is the recorded lines' amount where the return recorded
    quantities (:func:`refund_amount_for_return`), otherwise the order's
    remaining captured balance. Returns the refund, or ``None`` when there
    is nothing for the refund seam to move: an order whose money never
    reached the gateway (COD or uncaptured), a balance already fully
    refunded by another refund, or a return that already carries a refund.
    The seam itself stays the authority for eligibility, so those rules
    are not copied here.
    """
    if return_request.refund_id is not None:
        return None
    if not refund_due_for_return(return_request):
        return None

    # The capability check must be the same decision as the issuance:
    # checking in the admin and again here would leave a window where the
    # balance changes between the two and an unauthorized caller spends
    # money.
    ensure_refund_capability(getattr(request, "user", None), return_request)

    order = Order.objects.get(pk=return_request.order_id)
    amount = refund_amount_for_return(return_request)
    if amount is None:
        # A sweep pays the seam's remaining balance, which deducts active
        # PENDING reservations - money held, not money moved. If an
        # unrelated reservation (another operator's in-flight refund)
        # later expires unpaid, this approval would already have attached
        # the smaller refund and the difference would strand. Refuse the
        # approval until the hold settles or lapses; this return's own
        # keyed reservation is excluded so replay semantics stay intact.
        now = timezone.now()
        unrelated_reserved = Refund.objects.filter(
            order=order,
            status=Refund.Status.PENDING,
        ).exclude(idempotency_key=_refund_key(return_request)).filter(
            Q(reserved_until__isnull=True) | Q(reserved_until__gt=now)
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        if unrelated_reserved > 0:
            raise RefundRefused(
                f"Return request #{return_request.pk} cannot be approved "
                "yet: another refund reservation is still in flight "
                f"({quantize_money(unrelated_reserved)} held); approve "
                "again once it settles or expires so this return is not "
                "shortchanged.",
                code="conflict",
            )

    # PR182-delta3: a FAILED retry reuses its stored amount; the seam
    # rejects the same key carrying a recomputed, changed amount.
    # Tradeoff (#167): if that stored amount now exceeds the balance, the
    # seam refuses loudly every retry (operator-visible, retryable only
    # if a consuming hold lapses) rather than silently short-paying.
    if amount is not None:
        failed = Refund.objects.filter(
            order=order,
            idempotency_key=_refund_key(return_request),
            status=Refund.Status.FAILED,
        ).first()
        if failed is not None:
            amount = quantize_money(failed.amount)

    reason = (
        f"Return request #{return_request.pk}: "
        f"{return_request.get_reason_code_display()}"
    )
    if return_request.reason_note:
        reason = f"{reason} — {return_request.reason_note}"

    receipt = issue_refund(
        request,
        order_id=order.pk,
        amount=amount,
        reason=reason,
        idempotency_key=_refund_key(return_request),
        source="admin",
    )
    if receipt.refund.status != Refund.Status.PROCESSED:
        # task: PR193-delta4 -- unprocessed (e.g. blocked settle_overdrawn
        # replay) must not link/advance the return; it stays re-drivable.
        raise RefundGatewayError(
            "Refund for return could not be completed; operator review required."
        )
    return receipt.refund


def redrive_approved_return_refund(return_request, *, request):
    """Issue the refund for an APPROVED return that never got one (#167).

    Legacy/admin races can strand APPROVED + ``refund_id`` NULL with money
    still owing; the approval hook only runs on the REQUESTED->APPROVED
    edge, so this re-runs the same seam path and links the result exactly
    once (conditional update on still-unlinked).
    """
    if return_request.status != ReturnStatus.APPROVED:
        raise ReturnTransitionRefused(
            f"Return request #{return_request.pk} is not APPROVED; "
            "only an approved return can be re-driven."
        )
    if return_request.refund_id is not None:
        return None
    refund = issue_refund_for_return(return_request, request=request)
    if refund is None:
        return None
    # Link if still unlinked, whatever legal successor state a concurrent
    # decision reached during the gateway call: never overwrite, never
    # move status (the transition_return concurrent-link precedent).
    linked = ReturnRequest.objects.filter(
        pk=return_request.pk,
        refund__isnull=True,
    ).update(refund=refund)
    if linked != 1:
        logger.critical(
            "Return %s APPROVED re-drive issued refund %s but the row "
            "changed concurrently; refund left unlinked for operator review.",
            return_request.pk,
            refund.pk,
        )
        return refund
    return_request.refund = refund
    return refund


def _refund_failure_refusal(return_pk, *, action, exc):
    """The one operator-facing refusal for a failed approval/re-drive refund."""
    if isinstance(exc, RefundRefused):
        return ReturnTransitionRefused(
            f"Return request #{return_pk} was not {action}: {exc.message}."
        )
    return ReturnTransitionRefused(
        f"Return request #{return_pk} was not {action}: the payment "
        "gateway could not complete the refund."
    )


def _refund_on_approval(transition):
    """The approval hook: issue the refund and attach it to the move.

    A gateway/domain refusal raises :class:`ReturnTransitionRefused`, so
    the return stays in its previous status while the refund seam keeps
    its own FAILED/PENDING attempt row for reconciliation or retry.
    """
    try:
        refund = issue_refund_for_return(
            transition.return_request, request=transition.request
        )
    except (RefundGatewayError, RefundRefused) as exc:
        raise _refund_failure_refusal(
            transition.return_request.pk, action="approved", exc=exc
        ) from exc
    if refund is not None:
        transition.refund = refund


def _stamp_received(transition):
    """The received hook: stamp ``received_at`` for the ->received move.

    Written once: a return that already carries a receipt stamp keeps the
    original instant. ``delivered_at`` is deliberately untouched here -
    it snapshots the order's delivery at filing, a different event, and
    conflating the two would move the return window with the warehouse
    receipt.
    """
    if transition.return_request.received_at is None:
        transition.return_request.received_at = timezone.now()


# Import-time registration: the approval move is the one that must produce
# the refund, and the received move the one that must stamp the receipt.
# A future event layer registers its own hooks beside these ones.
register_transition_hook(ReturnStatus.APPROVED, _refund_on_approval)
register_transition_hook(ReturnStatus.RECEIVED, _stamp_received)
