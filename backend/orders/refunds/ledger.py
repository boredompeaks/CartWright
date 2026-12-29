"""What a booked refund does to the order, and what is still reserved."""

from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

from common.money import quantize_money

from ..models import Refund
from ..state import payment_transition_allowed

# Post-book seam: the ledger cannot import the subscribers that reserve money
# against it (held capture, ...), so they register a hook that runs inside the
# booking transaction, under the order lock. Idempotent, in registration order.
_REFUND_BOOKED_HOOKS: list = []


def register_refund_booked_hook(hook):
    """Register ``hook(order)`` to run after a refund is booked.

    A registry, so this ledger never imports its subscribers.
    """
    if hook not in _REFUND_BOOKED_HOOKS:
        _REFUND_BOOKED_HOOKS.append(hook)


def run_refund_booked_hooks(order):
    """Run the post-book hooks; the caller holds the order lock."""
    for hook in tuple(_REFUND_BOOKED_HOOKS):
        hook(order)


def apply_refund_to_payment(order, *, now=None):
    """Move the order's payment status for its PROCESSED refund total.

    Shared by the refund writer and the webhook. Returns the fields the caller
    must save, empty when the state machine refuses the move.

    An order that never reached captured money is not advanced; the Refund row
    still records what the provider reported.
    """
    refunded_total = Refund.refunded_total(order)
    target = (
        "refunded"
        if refunded_total >= quantize_money(order.total_amount)
        else "partially_refunded"
    )
    if not payment_transition_allowed(order.payment_status, target):
        return []
    order.payment_status = target
    order.refunded_at = order.refunded_at or now or timezone.now()
    return ["payment_status", "refunded_at"]


def echo_pairing(order, *, exclude_pks=(), now=None, require_attempt_evidence=False):
    """Pair live PENDING rows with the keyless webhook echoes of their money.

    An exact gateway id always pairs, and a row with a gateway id pairs with
    nothing else. ``require_attempt_evidence`` (worker admission) additionally
    ignores rows that never called the gateway, and reports an amount-only match
    as ``unattributable`` so admission defers.

    Returns ``(unrepresented_total, unattributable)``.

    An echo and its reservation are ONE provider money. A wrong pair over-sizes
    a worker call and starves the competing attempt. Settlement keeps the lenient
    default: the money already moved, so a false overdraw refusal is worse.
    """
    now = now or timezone.now()
    pending = list(
        Refund.objects.filter(order=order, status=Refund.Status.PENDING)
        .exclude(pk__in=exclude_pks)
        .filter(Q(reserved_until__isnull=True) | Q(reserved_until__gt=now))
        .order_by("pk")
    )
    echoes = list(
        Refund.objects.filter(
            order=order,
            status=Refund.Status.PROCESSED,
            idempotency_key__isnull=True,
            gateway_refund_id__isnull=False,
        ).order_by("pk")
    )
    represented_pks: set[int] = set()
    used_echo_pks: set[int] = set()
    # task: PR299-pair-identity -- exact provider id first, before any amount
    # heuristic can consume the echo it names.
    for reservation in pending:
        if not reservation.gateway_refund_id:
            continue
        for echo in echoes:
            if echo.pk in used_echo_pks:
                continue
            if echo.gateway_refund_id == reservation.gateway_refund_id:
                represented_pks.add(reservation.pk)
                used_echo_pks.add(echo.pk)
                break
    unattributable = False
    for reservation in pending:
        if reservation.pk in represented_pks or reservation.gateway_refund_id:
            continue
        for echo in echoes:
            if echo.pk in used_echo_pks:
                continue
            if quantize_money(echo.amount) != quantize_money(reservation.amount):
                # No provider call was ever committed, so the echo cannot be its money.
                continue
            if echo.created_at < reservation.created_at:
                continue
            if require_attempt_evidence:
                if reservation.gateway_attempted_at is None:
                    continue
                if echo.created_at < reservation.gateway_attempted_at:
                    continue
                unattributable = True
            represented_pks.add(reservation.pk)
            used_echo_pks.add(echo.pk)
            break
    unrepresented = sum(
        (
            quantize_money(reservation.amount)
            for reservation in pending
            if reservation.pk not in represented_pks
        ),
        Decimal("0.00"),
    )
    return unrepresented, unattributable


def unrepresented_reserved_total(order, *, exclude_pks=(), now=None):
    """Reserved money not already counted in the refunded total."""
    return echo_pairing(order, exclude_pks=exclude_pks, now=now)[0]
