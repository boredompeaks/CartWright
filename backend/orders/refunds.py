"""The refund seam - the ONE place this store gives money back.

Two layers, one committed boundary:

* :func:`refund_payment` translates an internal refund decision into the
  provider's refund call and nothing else. It is thin on purpose and mockable
  at one point, so the issuance path's durability can be tested without a
  network.
* :func:`issue_refund` is the issuance core: validation, the reservation, the
  balance gate, the gateway call, the payment-dimension move, the timestamp
  and the privileged-action record. It exists so the DRF seam
  (``orders.views.refund.admin_order_refund``), the admin actions
  (``orders.admin.OrderAdmin.issue_refund`` and
  ``RefundRequestAdmin.approve_requests``) and the return-approval hook
  (``orders.returns``) run the SAME writer rather than copies that can
  drift about what may be refunded or what a retry does.

The boundary is deliberately split across transactions:

1. :func:`reserve_refund` locks the order, computes the reservation-aware
   balance and commits a PENDING ``Refund`` row (with ``reserved_until``)
   BEFORE the provider is called. That commit is what makes the promise
   visible to every other writer.
2. The gateway call happens OUTSIDE any transaction and outside the order
   lock, so a slow provider cannot park the order's row lock.
3. Settlement (PROCESSED + payment dimension + audit) is one short atomic
   block; a gateway refusal flips the SAME reservation to FAILED in its own
   atomic block and never touches the payment dimension.

There is therefore no rollback of the attempt: a DEFINITIVE provider refusal
leaves an honest FAILED row (``failure_code`` says why) and releases its
reservation; an AMBIGUOUS outcome (timeout, transport error, 2xx without an
id) leaves the PENDING row exactly as reserved, because money may have moved
and only a human/reconciliation may release it. Before the request can leave,
``_execute_reservation`` commits ``gateway_attempted_at`` on the row; a
crashed process therefore leaves a PENDING reservation that stops reserving
money when ``reserved_until`` lapses, and ``sweep_refund_reservations``
records a lapsed ATTEMPTED row as FAILED ``reconcile_required`` (an
unattempted row keeps ``reservation_expired``). A ``reconcile_required`` row,
or a lapsed attempted PENDING row, refuses every new reservation for the
order until ``reconcile_refund_attempts`` binds the provider's answer.

Credentials are read from settings, which resolve ``RAZORPAY_KEY_ID`` /
``RAZORPAY_KEY_SECRET`` from the environment - no credential is written here.
``RAZORPAY_TIMEOUT`` bounds the gateway socket for the same reason
``EMAIL_TIMEOUT`` bounds the mail socket: the call is outside the row lock,
but an unbounded wait still parks a worker (and any caller waiting on the
response) for as long as the provider stays silent.
The amount is quantized with the shared ``common.money`` helper before it is
scaled to the provider's minor units, the same rounding rule the capture
amount uses in ``create_payment``, so paying and refunding cannot disagree
about one amount.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.admin.models import ADDITION
from django.db import DatabaseError, OperationalError, transaction
from django.db.models import Q
from django.utils import timezone

from common import notifications
from common.audit import log_api_action
from common.models import AuditEvent
from common.money import (
    DEFAULT_CURRENCY_EXPONENT,
    StorageInexactError,
    currency_exponent,
    is_exact_minor_units,
    quantize_for_storage,
    quantize_money,
    to_minor_units,
)

from ._deadlock import with_deadlock_retries
from .lifecycle import REFUND_SETTLED, LifecycleEvent, emit
from .models import REFUND_ALLOWED_TRANSITIONS, Order, Refund
from .provider import (
    REFUND_ATTEMPT_NOTE,
    ProviderRefundNotFound,
    ProviderRefundRefused,
    ProviderUnavailable,
    get_provider_adapter,
)
from .state import (
    COD_PAYMENT_STATUSES,
    PAYMENT_METHOD_COD,
    REFUND_TARGET_PAYMENT_STATUSES,
    payment_transition_allowed,
)
from .tax import refund_tax_portion

logger = logging.getLogger(__name__)

# A reservation lapses after this if the gateway call or the settlement never
# completes. A lapsed PENDING row stops reducing the order's refundable
# balance; the sweep command records the lapse as a FAILED row. It is never
# silently deleted or left dangling.
RESERVATION_TTL = timedelta(minutes=10)


class RefundGatewayError(Exception):
    """The gateway OUTCOME IS UNKNOWN: money may or may not have moved.

    Raised for a missing payment reference (defensive only), every
    ambiguous provider/transport failure (timeout, connection error, gateway
    or server error, signature error, anything unexpected), and a 2xx
    response that carries no refund id. The writer deliberately leaves the
    PENDING reservation untouched - the reservation is held until its
    ``reserved_until`` so a possibly-moved refund cannot be issued twice
    meanwhile - and records the unknown outcome in the audit trail before
    raising. Callers MUST surface the failure rather than roll anything back
    or retry the same attempt blindly. The provider's own message rides the
    exception text for the caller's log lines - never for an API response.
    """


class RefundGatewayRefused(RefundGatewayError):
    """The provider DEFINITIVELY refused: no money moved.

    Raised when the provider answers with its own business rejection
    (``razorpay.errors.BadRequestError``): the request was rejected before
    any money moved, so the writer can release the reservation and settle
    the row FAILED with ``failure_code=provider_refused``. This is a
    subclass of :class:`RefundGatewayError`, so every caller that surfaces a
    gateway failure keeps working; the writer catches it first to tell a
    definitive refusal from an ambiguous outcome.
    """


class RefundRecoveryPending(Exception):
    """The gateway settled but neither the settle nor its recovery marker committed.

    The provider id is known only in memory, so the row is left to its lease:
    the sweep records it ``reconcile_required`` and
    ``reconcile_refund_attempts`` binds the provider's answer. Raised instead
    of the retryable timeout so a task fails loudly rather than retrying into
    a no-op success.
    """


def _minor_units(amount, currency):
    """``Decimal('10.00') -> 1000``: the provider counts in the currency's
    smallest unit, quantized once here so the provider never rounds again."""
    return to_minor_units(amount, currency)


def refund_payment(*, payment_id, amount, idempotency_key, currency=None):
    """Refund ``amount`` of a captured payment; return the refund id.

    The provider transport is the configured adapter's (P1): this seam keeps
    only the store's money scaling and the refund taxonomy. ``amount`` is the
    store's Decimal money, not provider units - the scaling is this
    function's job, using ``currency`` (the order's own currency; the store
    default when a direct caller omits it). ``idempotency_key`` is required
    and rides the request as the provider's refund-idempotency header
    (``X-Refund-Idempotency`` for Razorpay — see
    ``orders.provider.RazorpayAdapter.create_refund``), so a retry after a
    lost response cannot move the same money twice. A provider business
    rejection raises :class:`RefundGatewayRefused` (definitive, no money
    moved); every other failure and a 2xx response without an id raise
    :class:`RefundGatewayError` (ambiguous, money state unknown).
    """
    if not payment_id:
        raise RefundGatewayError("no captured payment reference to refund")
    if currency is None:
        currency = settings.DEFAULT_CURRENCY

    try:
        return get_provider_adapter().create_refund(
            payment_id, _minor_units(amount, currency), idempotency_key
        )
    except ProviderRefundRefused as exc:
        # The provider's own business rejection: it explicitly said no and
        # no money moved, so the caller may release the reservation.
        raise RefundGatewayRefused(str(exc)) from exc
    except ProviderUnavailable as exc:
        # AMBIGUOUS: the request may have reached the provider and money may
        # have moved. The writer must not touch the reservation for this
        # branch.
        raise RefundGatewayError(str(exc)) from exc
    except Exception as exc:
        # AMBIGUOUS (safe default, as pre-P1): conversion failures (evaluated
        # inside the try) and unexpected adapter errors leave the reservation
        # untouched rather than escaping raw.
        raise RefundGatewayError(f"{type(exc).__name__}: {exc}") from exc


class RefundRefused(Exception):
    """A refund the store refuses before any money moves.

    ``message`` is operator-facing and shown verbatim; ``code`` is the
    machine-readable bucket the API maps to 404/400/409.
    """

    def __init__(self, message, code="conflict"):
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass(frozen=True)
class RefundReceipt:
    """What one issuance attempt produced.

    ``replayed`` means the ``Idempotency-Key`` collapsed this call onto a refund
    that already existed: no new row, no second gateway call.
    """

    refund: Refund
    order: Order
    replayed: bool


@dataclass(frozen=True)
class _Reservation:
    """The committed reservation a gateway attempt acts on."""

    refund: Refund
    order: Order
    remaining: Decimal
    replayed: bool
    # task: PR193-delta2 -- worker claim token; None on the sync path (ungated).
    claim_token: str | None = None
    # task: PR356-r3 -- the provider already issued this row's money under
    # its gateway id (the settle-timeout marker): the retry only settles it,
    # so it must never resize the amount or refuse it for local balance.
    issued_at_gateway: bool = False


# The refund FSM (#167/#168/#183): every status write goes through
# _transition_refund, which asserts REFUND_ALLOWED_TRANSITIONS (models.py,
# re-exported above). Named conditions: FAILED->PENDING needs attestation
# "provider_refused_locked_retry" or "expired_reopen_verified";
# ->FAILED(reservation_expired) needs "sweep".
_REFUND_CREATE_STATUSES = {Refund.Status.PENDING, Refund.Status.PROCESSED}


def _transition_refund(
    refund,
    target,
    *,
    expected_from,
    attestation=None,
    expected_claim_token=None,
    **fields,
):
    """Move ``refund`` to ``target`` by conditional update; return rowcount.

    ``expected_from=None`` creates the (unsaved) row at ``target``.
    Attested exemptions off-table: PROCESSED->PENDING only as
    "coalesce_restore", any->PROCESSED only as "force_settle" (gateway
    money already moved) — both logged critical by their callers.

    Every entry into PROCESSED freezes the refund's tax portion here, so the
    caller must hold the Order lock for that edge.
    """
    if target == Refund.Status.PROCESSED and expected_from != target:
        fields["tax_amount"] = refund_tax_portion(refund.order, refund)
    elif target != Refund.Status.PROCESSED and expected_from == Refund.Status.PROCESSED:
        fields["tax_amount"] = Decimal("0.00")
    if expected_from is None:
        if target not in _REFUND_CREATE_STATUSES:
            raise ValueError(
                f"Refund cannot be created at '{target}'; "
                f"allowed: {sorted(_REFUND_CREATE_STATUSES)}."
            )
        for name, value in fields.items():
            setattr(refund, name, value)
        refund.status = target
        refund.save()
        return 1
    if (
        expected_from == Refund.Status.FAILED
        and target == Refund.Status.PENDING
        and attestation
        not in ("provider_refused_locked_retry", "expired_reopen_verified")
    ):
        raise ValueError(
            "Refund FAILED->PENDING requires provider_refused_locked_retry "
            "or expired_reopen_verified attestation."
        )
    if (
        target == Refund.Status.FAILED
        and fields.get("failure_code") == Refund.FailureCode.RESERVATION_EXPIRED
        and attestation != "sweep"
    ):
        raise ValueError(
            "Refund ->FAILED(reservation_expired) is the sweep caller's edge only."
        )
    if target not in REFUND_ALLOWED_TRANSITIONS.get(expected_from, set()):
        exempt = (
            attestation == "coalesce_restore"
            and expected_from == Refund.Status.PROCESSED
            and target == Refund.Status.PENDING
        ) or (attestation == "force_settle" and target == Refund.Status.PROCESSED)
        # A proof field write on the same status: the provider listing showed
        # this attempt moved nothing. Never a status change, never money.
        exempt = exempt or (
            attestation == "reconcile_verified_absent"
            and expected_from == Refund.Status.FAILED
            and target == Refund.Status.FAILED
        )
        if not exempt:
            raise ValueError(
                f"Refund cannot move from '{expected_from}' to '{target}'. "
                f"Allowed from '{expected_from}': "
                f"{sorted(REFUND_ALLOWED_TRANSITIONS.get(expected_from, set()))}."
            )
    updates = dict(fields)
    updates["status"] = target
    updates.setdefault("updated_at", timezone.now())
    claim_qs = Refund.objects.filter(pk=refund.pk, status=expected_from)
    if expected_claim_token is not None:  # task: PR193-delta2 settle/refuse gate
        claim_qs = claim_qs.filter(claim_token=expected_claim_token)
    updated = claim_qs.update(**updates)
    if updated == 1:
        for name, value in updates.items():
            setattr(refund, name, value)
    return updated


def _parse_amount(value, currency):
    """Parse one caller-supplied amount for ``currency`` into storage money.

    The amount is quantized to the currency's exponent and then to the
    (10, 2) storage form, and refused unless exact in both: a KWD ``1.005``
    is a whole number of fils but cannot be stored at 2 dp, and a fractional
    JPY ``0.60`` is not a whole yen, so either would silently move different
    money than was asked for. For a 2-dp currency, exponent quantization
    and storage quantization are the same HALF_EVEN step, so the pinned
    store rounding (INR ``0.015`` -> ``0.02``) is kept; non-2-dp currencies
    get no rounding at all. A value that is not money, or not a positive
    finite amount, is a domain refusal (never an arithmetic crash).
    """
    code = str(currency or "").strip().upper()
    try:
        # The value is stringified before it is parsed, so a JSON number never
        # becomes binary-float money.
        parsed = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        raise RefundRefused("amount must be a decimal amount", code="invalid") from None
    # NaN/Infinity parse as Decimals but are not money, and comparing one
    # raises - so they are refused before any comparison (the is_finite()
    # short-circuit is what makes that safe).
    if not parsed.is_finite() or parsed <= Decimal("0"):
        raise RefundRefused("amount must be a positive decimal amount", code="invalid")
    exponent = currency_exponent(currency)
    if exponent is None:
        raise RefundRefused(f"amount currency {code} has no minor unit", code="invalid")
    if exponent != DEFAULT_CURRENCY_EXPONENT and not is_exact_minor_units(
        parsed, currency
    ):
        raise RefundRefused(
            f"Refund of {parsed} {code} is not an exact number of {code} minor units",
            code="invalid",
        )
    try:
        amount = quantize_for_storage(parsed, currency)
    except StorageInexactError:
        raise RefundRefused(
            f"Refund of {parsed} {code} is not exactly representable in the "
            "store's 2-decimal money columns",
            code="invalid",
        ) from None
    except (ArithmeticError, TypeError, ValueError):
        # A value too large for 2-dp money must be refused, never raise out
        # of the arithmetic.
        raise RefundRefused("amount must be a decimal amount", code="invalid") from None
    if amount <= Decimal("0.00"):
        raise RefundRefused("amount must be a positive decimal amount", code="invalid")
    return amount


def _has_legacy_capture_scale(order):
    """True when a non-2-decimal order was captured under the old x100 scale.

    Such a payment's provider amount is not the amount the current exponent
    would produce, so a refund computed from the local balance would move
    the wrong money. It must be reconciled against the gateway first.
    """
    exponent = currency_exponent(order.currency)
    if exponent in (None, 2):
        return False
    if order.razorpay_order_minor_units is None:
        return True
    return order.razorpay_order_minor_units != to_minor_units(
        order.total_amount, order.currency
    )


# Post-book reconciliation seam: the ledger cannot import the subscribers
# that reserve money against it (held capture, ...), so they register a hook
# that runs inside the booking transaction, under the order lock, once a
# refund is booked. Idempotent per hook, in registration order.
_REFUND_BOOKED_HOOKS: list = []


def register_refund_booked_hook(hook):
    """Register ``hook(order)`` to run after a refund is booked."""
    if hook not in _REFUND_BOOKED_HOOKS:
        _REFUND_BOOKED_HOOKS.append(hook)


def run_refund_booked_hooks(order):
    """Run the post-book hooks; the caller holds the order lock."""
    for hook in tuple(_REFUND_BOOKED_HOOKS):
        hook(order)


def _fingerprint_reason(reason):
    """The reason component of a refund's idempotency fingerprint.

    task: PR356-r5 -- SC-3.7 names the fingerprint ``(amount, reason, line
    allocation)``. No line allocation exists on this write path (neither the
    ``Refund`` row nor the refund seam carries one), so amount + reason is
    the comparable fingerprint. ``issue_refund`` strips the reason it stores,
    so stripping both sides compares like with like without folding two
    genuinely different operator explanations together.
    """
    return (reason or "").strip()


def _claim_issued_marker(refund):
    """task: PR356-r4 -- CAS-claim a settle-timeout marker for a retry, or None.

    A PENDING row carrying a gateway id was already issued at the provider:
    its local settle failed and the settle handler released the claim (the
    marker). Any retry may finish that settlement - never call the gateway
    again - but only one at a time, so it takes the same claim the worker
    entry does. A live claim stays a refusal: it is honest and recoverable
    when that holder settles or its lease lapses.
    """
    if refund.gateway_refund_id is None or refund.claim_token is not None:
        return None
    now = timezone.now()
    token = uuid.uuid4().hex
    lease_until = max(
        refund.reserved_until or now,
        now + timedelta(seconds=2 * settings.RAZORPAY_TIMEOUT + 60),
    )
    claimed = Refund.objects.filter(
        pk=refund.pk,
        status=Refund.Status.PENDING,
        gateway_refund_id__isnull=False,
        claim_token__isnull=True,
    ).update(claim_token=token, reserved_until=lease_until, updated_at=now)
    if claimed != 1:
        return None
    refund.claim_token = token
    refund.reserved_until = lease_until
    return token


def reserve_refund(
    request,
    *,
    order_id,
    amount=None,
    reason="",
    idempotency_key=None,
    expired_reopen_verified=False,
    claim_issued=True,
):
    """Reserve refundable balance for one gateway attempt.

    This is the ONE admission path for every refund surface. It runs inside its
    own ``transaction.atomic()``: the Order row is locked, the balance is
    recomputed (PROCESSED money plus active PENDING reservations), and the
    PENDING reservation is committed before the lock is released. The gateway
    call happens after this returns, outside both the transaction and the
    lock.

    A keyed retry is resolved under the lock:

    * PROCESSED -> replay result, no new row and no gateway call;
    * PENDING -> "already in progress" refusal. A lapsed PENDING row is
      treated the same way on purpose: this writer never resurrects a
      reservation whose provider outcome is unknown, and a dying process
      settles it as FAILED; a lapsed row then stays forensic only;
      a PENDING row carrying a provider id (the settle-timeout marker)
      is different: the money already moved, so a same-fingerprint retry
      may finish the settlement. Its fingerprint is
      ``(amount, reason)`` -- line allocation does not exist on this
      write path -- and a changed reason is a conflict, never a
      settlement of the original. ``claim_issued=False`` is for
      enqueue-only callers: they return the marker unclaimed instead of
      taking an execution claim they cannot hand to the worker;
    * FAILED -> the SAME row is retried in place (the unique index forbids a
      second row with that key). An explicit amount must equal the stored
      amount; otherwise the stored amount is reused. The reset is part of
      this transaction.

    Returns a :class:`_Reservation` carrying the row, the order, the
    pre-reservation remaining balance and the replay flag.
    """
    with transaction.atomic():
        try:
            order = Order.objects.select_for_update().get(id=order_id)
        except Order.DoesNotExist as error:
            raise RefundRefused("Order not found", code="not_found") from error

        # F3: COD money never touched the gateway - cod_pending captured
        # nothing and cod_collected was cash at the door - so the gateway
        # refund seam refuses both before any balance arithmetic. This is
        # the sole admission path, so returns/admin/API all stop here.
        if (
            order.payment_method == PAYMENT_METHOD_COD
            or order.payment_status in COD_PAYMENT_STATUSES
        ):
            raise RefundRefused(
                "Cash on delivery orders cannot be refunded through the "
                "payment gateway",
                code="invalid",
            )

        # This order's refund rows, locked beside the order row, and
        # materialized because that is what makes the lock take effect.
        # What makes the ATTEMPT safe is the Order row lock above: every
        # refund writer for this order takes it first, so no other writer can
        # append or settle a refund between this transaction's balance read
        # and its commit. This list serves the replay probe below; the
        # balance itself comes from refundable_remaining's aggregate.
        order_refunds = list(Refund.objects.select_for_update().filter(order=order))

        reservation = None
        explicit_amount = None
        if idempotency_key is not None:
            reservation = next(
                (
                    row
                    for row in order_refunds
                    if row.idempotency_key == idempotency_key
                ),
                None,
            )
            if reservation is not None:
                if reservation.status == Refund.Status.PROCESSED:
                    # Benign keyed retry, so INFO rather than WARNING: the
                    # same judgement as checkout's replay-collapse log.
                    logger.info(
                        "Refund idempotency: refund %s replayed for order %s "
                        "(Idempotency-Key)",
                        reservation.id,
                        order.pk,
                    )
                    return _Reservation(
                        refund=reservation,
                        order=order,
                        remaining=order.refundable_remaining,
                        replayed=True,
                    )
                if reservation.status == Refund.Status.PENDING:
                    if amount is not None:
                        explicit_amount = _parse_amount(amount, order.currency)
                        if explicit_amount != quantize_money(reservation.amount):
                            raise RefundRefused(
                                "Idempotency-Key was used with a different amount",
                                code="conflict",
                            )
                    if reservation.gateway_refund_id is not None:
                        # task: PR356-r5 -- SC-3.7 fingerprints a refund key on
                        # (amount, reason, line allocation). This write path has
                        # no line allocation (neither the row nor the seam
                        # carries one), and the amount was just checked, so the
                        # reason is the remaining component. A retry that only
                        # reuses the key is not the original request: settling
                        # the marker under different operator words would
                        # report success for something that was never asked.
                        if _fingerprint_reason(
                            reservation.reason
                        ) != _fingerprint_reason(reason):
                            raise RefundRefused(
                                "Idempotency-Key was used with a different reason",
                                code="conflict",
                            )
                        if not claim_issued:
                            # task: PR356-r5 -- enqueue-only caller: it hands
                            # the work to the worker and cannot transfer a
                            # claim, so it must not take one. Unclaimed, the
                            # worker entry claims the marker and settles the
                            # provider-issued money exactly once.
                            return _Reservation(
                                refund=reservation,
                                order=order,
                                remaining=order.refundable_remaining,
                                replayed=False,
                                issued_at_gateway=True,
                            )
                    claim_token = _claim_issued_marker(reservation)
                    if claim_token is None:
                        raise RefundRefused(
                            "A refund with this idempotency key is already in progress",
                            code="conflict",
                        )
                    # The provider already issued this money under the marker
                    # id: the retry only finishes the settlement, so it is
                    # never resized or refused for local balance.
                    return _Reservation(
                        refund=reservation,
                        order=order,
                        remaining=order.refundable_remaining,
                        replayed=False,
                        claim_token=claim_token,
                        issued_at_gateway=True,
                    )
                if reservation.status == Refund.Status.FAILED and amount is not None:
                    # Retry in place: the unique index owns this key, so a
                    # second row is not an option. An explicit amount that
                    # disagrees with the stored one is a different request
                    # wearing the same key, not a retry. A FAILED row whose
                    # failure_code is reservation_expired is reopened here
                    # too — but only after _verify_expired_reopen (called by
                    # issue_refund BEFORE this lock is taken) fetched the
                    # refund from the provider outside the lock and found it
                    # absent; this writer is never called directly in prod.
                    explicit_amount = _parse_amount(amount, order.currency)
                    if explicit_amount != quantize_money(reservation.amount):
                        raise RefundRefused(
                            "Idempotency-Key was used with a different amount",
                            code="conflict",
                        )

        now = timezone.now()
        blocking = Refund.unresolved_attempts(
            order,
            now=now,
            # A verified retry of the blocking row itself is not a NEW
            # reservation: it reuses the row and its provider idempotency key.
            exclude_pk=(
                reservation.pk
                if reservation is not None and expired_reopen_verified
                else None
            ),
        ).exists()
        if blocking:
            raise RefundRefused(
                "This order has a refund attempt whose gateway outcome is "
                "unknown; reconcile it before refunding again",
                code="conflict",
            )

        # The balance gate comes first because it is the reason a fully
        # refunded order cannot be refunded again; the payment-status gate
        # below then covers the orders that were never captured. A FAILED
        # retry's own row no longer reserves anything, so it cannot
        # double-count against its own retry.
        remaining = order.refundable_remaining
        if remaining <= Decimal("0.00"):
            raise RefundRefused("Order has no refundable balance left")

        # [R-10.1] Eligibility is asked of the machine, not restated here: a
        # refund moves the payment dimension onto one of the two refund
        # values, so the row's current payment must be one the machine
        # declares an edge FROM (payment_transition_allowed over
        # PAYMENT_ALLOWED_TRANSITIONS - captured or partially_refunded
        # today). pending / failed declare no refund edge, so
        # they are refused before anything is written.
        if not any(
            payment_transition_allowed(order.payment_status, target)
            for target in REFUND_TARGET_PAYMENT_STATUSES
        ):
            raise RefundRefused(
                f"Order payment is '{order.payment_status}'; "
                f"only a captured payment can be refunded."
            )

        if not order.razorpay_payment_id:
            # A cash-on-delivery order carries no provider payment to
            # reverse, and the seam has nothing to call: refuse rather than
            # write a refund row no money moved behind.
            raise RefundRefused(
                "Order has no captured payment to refund at the gateway"
            )

        if _has_legacy_capture_scale(order):
            raise RefundRefused(
                "This order was captured at the legacy currency scale; "
                "reconcile it with the gateway before refunding.",
                code="conflict",
            )

        if reservation is not None:
            # FAILED retry: use the stored amount (never re-derive it from
            # what happens to be left now). An explicit amount was parsed and
            # equality-checked above.
            amount = (
                quantize_money(reservation.amount)
                if amount is None
                else explicit_amount
            )
        elif amount is None:
            # No amount asked for: the rest of the order's money.
            amount = remaining
        else:
            amount = _parse_amount(amount, order.currency)

        # The provider moves whole minor units, so an amount that would be
        # rounded (0.60 JPY -> 1 JPY) must be refused: the row would record
        # 0.60 while the provider paid 1, leaving the balance wrong.
        if not is_exact_minor_units(amount, order.currency):
            raise RefundRefused(
                f"Refund of {amount} {order.currency} is not an exact number "
                f"of {order.currency} minor units",
                code="invalid",
            )

        # A retry still has to fit the CURRENT balance: another refund may
        # have consumed money since the failed attempt was written.
        if amount > remaining:
            raise RefundRefused(
                f"Refund of {amount} exceeds the refundable balance of {remaining}"
            )

        now = timezone.now()
        reserved_until = now + RESERVATION_TTL
        if reservation is None:
            reservation = Refund(
                order=order,
                amount=amount,
                reason=reason,
                # The order's payment dimension below is the authority on what
                # is left.
                kind=(Refund.Kind.FULL if amount == remaining else Refund.Kind.PARTIAL),
                actor=request.user,
                idempotency_key=idempotency_key,
            )
            _transition_refund(
                reservation,
                Refund.Status.PENDING,
                expected_from=None,
                reserved_until=reserved_until,
            )
        else:
            # Reset the SAME FAILED row into an active reservation. Its
            # amount is fixed by the idempotency contract; the fresh note
            # and actor describe this retry. The previous failure's code no
            # longer explains a PENDING row, so it is cleared here.
            if reservation.failure_code in (
                Refund.FailureCode.RESERVATION_EXPIRED,
                Refund.FailureCode.RECONCILE_REQUIRED,
            ):
                attestation = (
                    "expired_reopen_verified" if expired_reopen_verified else None
                )
            else:
                attestation = "provider_refused_locked_retry"
            _transition_refund(
                reservation,
                Refund.Status.PENDING,
                expected_from=Refund.Status.FAILED,
                attestation=attestation,
                reserved_until=reserved_until,
                failure_code=None,
                # The retry calls the gateway again, and any id left on the
                # FAILED row is stale (verified absent at the provider, or
                # refused): keeping it would let the executor mistake it for
                # a known gateway result and skip the new call.
                gateway_refund_id=None,
                # gateway_attempted_at is deliberately KEPT: a provider
                # lookup with no refund id is NotFound by construction, so the
                # retry carries the earlier evidence until a call actually
                # settles it. Clearing it here would let a crash between this
                # commit and the next attempt read as an untouched expiry.
                reconciled_absent_at=None,  # a retry invalidates the proof
                reason=reason,
                actor=request.user,
                claim_token=None,  # task: PR193-delta2 clear any stuck worker claim
            )

        return _Reservation(
            refund=reservation,
            order=order,
            remaining=remaining,
            replayed=False,
        )


def _run_on_settled(on_settled, receipt):
    """Run the caller's settle hook inside its own SAVEPOINT.

    The hook runs inside the settlement transaction but under a nested
    ``transaction.atomic()``, so it gets its own SAVEPOINT. A hook failure -
    including a SQL failure that PostgreSQL would otherwise use to abort the
    whole settlement transaction - rolls back only the hook; the PROCESSED
    row and the provider's money move survive. Callers that need their own
    bookkeeping atomic with the settlement get that chance here, and a
    failure is visible in the log rather than in the money trail.
    """
    if on_settled is None:
        return
    try:
        with transaction.atomic():
            on_settled(receipt)
    except Exception:
        logger.exception(
            "Refund settle hook failed for refund %s (order %s); "
            "settlement is kept, hook work is not.",
            receipt.refund.pk,
            receipt.order.pk,
        )


def _audit_source(surface, request):
    """AuditEvent source for a refund outcome event (#186/Devin).

    Staff callers map their surface ("API" from the DRF seam, "admin" from
    admin actions/returns) onto the indexed source; actorless jobs
    (held-capture auto-refund, reconcile command) and unknown surfaces
    stay SYSTEM — a staff actor must not be filed as a system event.
    """
    actor = getattr(request, "user", None)
    if actor is None or not getattr(actor, "is_authenticated", False):
        return AuditEvent.Source.SYSTEM
    return {
        "api": AuditEvent.Source.API,
        "admin": AuditEvent.Source.ADMIN,
    }.get(str(surface).lower(), AuditEvent.Source.SYSTEM)


def _audit_expired_reopen_blocked(request, refund, order, detail, source="system"):
    """Savepoint-guarded audit for a blocked expired-row reopen."""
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
    # #186: the audit page reads AuditEvent only, so the LogEntry above is
    # mirrored here (own savepoint: an audit failure must not disturb the
    # blocked-reopen outcome the caller is about to raise).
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
                source=_audit_source(source, request),
            )
    except Exception:
        logger.exception(
            "Failed to record AuditEvent for blocked refund reopen %s.",
            refund.pk,
        )


class _ExpiredRowChanged(Exception):
    """The expired row moved between provider verification and recovery."""


class _EchoNotAdoptable(Exception):
    """The echo candidate cannot be proven to belong to the expired attempt.

    Raised under the order lock: the echo vanished, or another attempt could
    have issued it. The caller reopens under the row-derived key instead.
    """


def _echo_candidate(order, expired):
    """The keyless PROCESSED webhook echo a lost response may have left.

    Candidate only: the caller still verifies its provider id at the
    provider. Keyed rows are excluded — they are independent attempts
    whose replay row and return links must never be coalesced away.
    """
    if expired.gateway_refund_id:
        return None
    if expired.reconciled_absent_at is not None:
        # A complete provider listing already proved this attempt moved
        # nothing; an amount-only echo could be another attempt's money.
        # The same-key retry reissues under the row-derived provider key,
        # which the provider dedupes, so no echo adoption is needed.
        return None
    # Window closes at the sweep stamp (expired.updated_at): a genuine
    # lost-response echo lands while the reservation is still pending,
    # never after it was already settled FAILED.
    echo = (
        Refund.objects.filter(
            order=order,
            status=Refund.Status.PROCESSED,
            amount=expired.amount,
            gateway_refund_id__isnull=False,
            created_at__gte=expired.created_at,
            created_at__lte=expired.updated_at,
            idempotency_key__isnull=True,
        )
        .order_by("id")
        .first()
    )
    if echo is None:
        return None
    return echo.pk, echo.gateway_refund_id


def _raise_if_settle_overdrawn(receipt):
    # task: PR193-delta4 -- at the issue_refund seam a fresh settle_overdrawn
    # surfaces as failure, not a success receipt (returns/admin/API).
    refund = receipt.refund
    if (
        not receipt.replayed
        and refund.status == Refund.Status.FAILED
        and refund.failure_code == Refund.FailureCode.SETTLE_OVERDRAWN
    ):
        raise RefundGatewayError(
            "Refund settled at the gateway but exceeds the available "
            "balance (settle_overdrawn); operator review required."
        )


def _recover_and_settle(
    *,
    expired,
    order,
    echo_pk,
    gateway_refund_id,
    request,
    source,
    on_settled,
    echo_owned_by_note=False,
):
    """Coalesce a verified echo and settle the attempt in one transaction.

    A crash or deadlock anywhere rolls the echo delete back, so the
    PROCESSED ledger row accounting for moved money can never vanish
    alone; the order lock is taken first (reserve_refund's lock order).

    The echo ownership decision is re-made HERE, under that lock: the
    candidate was read before the provider call, so it may have been
    coalesced away or another attempt may have since become its plausible
    owner. A vanished or unowned echo raises :class:`_EchoNotAdoptable`
    before any write, and the caller reopens under the row-derived key.
    """

    def _once():
        with transaction.atomic():
            locked_order = Order.objects.select_for_update().get(pk=order.pk)
            expired.refresh_from_db()
            if echo_pk is not None:
                echo = Refund.objects.select_for_update().filter(pk=echo_pk).first()
                if echo is None:
                    raise _EchoNotAdoptable("the echo row vanished")
                if not echo_owned_by_note and _echo_may_belong_to_another(
                    locked_order, echo, exclude_pk=expired.pk
                ):
                    raise _EchoNotAdoptable("another attempt could have issued it")
                logger.info(
                    "Refund %s recovery coalescing webhook echo %s "
                    "(gateway %s) onto the expired attempt.",
                    expired.pk,
                    echo_pk,
                    gateway_refund_id,
                )
                Refund.objects.filter(pk=echo_pk).delete()
            updated = _transition_refund(
                expired,
                Refund.Status.PENDING,
                expected_from=Refund.Status.FAILED,
                attestation="expired_reopen_verified",
                gateway_refund_id=gateway_refund_id,
                reserved_until=timezone.now() + RESERVATION_TTL,
                failure_code=None,
                gateway_attempted_at=None,  # no new call before this settle
                reconciled_absent_at=None,
            )
            if updated != 1:
                raise _ExpiredRowChanged
            return _settle_refund(
                reservation=_Reservation(
                    refund=expired,
                    order=locked_order,
                    remaining=locked_order.refundable_remaining,
                    replayed=False,
                ),
                gateway_refund_id=gateway_refund_id,
                request=request,
                source=source,
                on_settled=on_settled,
            )

    return with_deadlock_retries(_once, attempts=3)


def _verify_expired_reopen(
    *, request, order_id, idempotency_key, source, on_settled, amount=None
):
    """Verify a reservation_expired row at the provider before any reopen.

    Runs OUTSIDE every transaction and lock (the network call must never park
    the order row). Returns ``(None, verified)`` when there is no expired
    candidate (``verified=False``) or the provider definitively has no such
    refund (NotFound, ``verified=True``) — the caller proceeds into
    :func:`reserve_refund`'s existing locked reopen carrying the flag. Returns a
    receipt when the provider refund is cleanly settled (processed, exact
    amount/currency/payment binding): the row is flipped FAILED->PENDING
    with the gateway id attached in one short write, then the existing
    :func:`_settle_refund` idiom settles it — no new gateway refund call.
    Every other outcome fails closed as ambiguous (:class:`RefundGatewayError`,
    the existing taxonomy): an existing-but-not-clean refund keeps the row
    FAILED with the gateway id attached where possible, and an unavailable
    lookup leaves the row expired. (No gateway id recorded answers
    NotFound — nothing to find — and the reopen rides the row-derived
    provider idempotency key, the pre-existing dedupe for that shape.) An
    echo candidate whose provider record is not attributable to this row
    (its attempt note names another attempt or is absent) is ignored the same
    way: ``(None, True)``, because the row-derived key makes the reopen
    idempotent if this attempt already paid, while adopting the echo would
    settle this row with another attempt's money.
    """
    order = Order.objects.filter(pk=order_id).first()
    if order is None:
        return None, False
    expired = (
        Refund.objects.filter(
            order=order,
            idempotency_key=idempotency_key,
            status=Refund.Status.FAILED,
            failure_code__in=(
                Refund.FailureCode.RESERVATION_EXPIRED,
                Refund.FailureCode.SETTLE_OVERDRAWN,  # PR193-delta3 self-heal
                # Possibly-moved attempt: the same provider verification the
                # expired shape gets, and the same row-derived gateway key.
                Refund.FailureCode.RECONCILE_REQUIRED,
            ),
        )
        .order_by("id")
        .first()
    )
    if expired is None:
        return None, False
    if (
        expired.failure_code == Refund.FailureCode.SETTLE_OVERDRAWN
        and quantize_money(expired.amount) > order.refundable_remaining
    ):
        # PR193-delta3: still overdrawn stays FAILED quietly (INFO, no fetch).
        logger.info(
            "Refund %s settle_overdrawn still exceeds available %s "
            "for order %s; stays FAILED for a later reconcile.",
            expired.pk,
            order.refundable_remaining,
            order.pk,
        )
        return RefundReceipt(refund=expired, order=order, replayed=True), True
    # Lost-response recovery (#189 Devin): with #168 the webhook echo lands
    # as its own PROCESSED row while this reservation never learned the
    # provider id. A keyless same-amount echo is a candidate only — the
    # fetch + clean binding below verify it before any coalesce.
    echo_pk = None
    echo_gateway_id = None
    candidate = _echo_candidate(order, expired)
    if candidate is not None:
        echo_pk, echo_gateway_id = candidate
    try:
        record = get_provider_adapter().fetch_refund(
            order.razorpay_payment_id,
            expired.gateway_refund_id or echo_gateway_id,
        )
    except ProviderRefundNotFound:
        logger.info(
            "Refund %s (order %s) reservation_expired verified absent at "
            "provider; reopen allowed.",
            expired.pk,
            order.pk,
        )
        return None, True
    except ProviderUnavailable as exc:
        detail = f"provider refund lookup unavailable ({exc})"
        _audit_expired_reopen_blocked(request, expired, order, detail, source)
        raise RefundGatewayError(str(exc)) from exc
    except Exception as exc:
        detail = f"provider refund lookup failed ({type(exc).__name__}: {exc})"
        _audit_expired_reopen_blocked(request, expired, order, detail, source)
        raise RefundGatewayError(f"{type(exc).__name__}: {exc}") from exc

    gateway_refund_id = record.id or expired.gateway_refund_id or echo_gateway_id
    try:
        clean = (
            bool(gateway_refund_id)
            and record.status == "processed"
            and not isinstance(record.amount_minor, bool)
            and isinstance(record.amount_minor, int)
            and record.amount_minor == _minor_units(expired.amount, order.currency)
            and isinstance(record.currency, str)
            and record.currency.upper() == str(order.currency).upper()
            and (
                not record.payment_id or record.payment_id == order.razorpay_payment_id
            )
        )
    except Exception:
        clean = False
    if clean:
        # #183: a caller explicit amount binds the clean settle too, exactly
        # as the locked retry's equality check binds it (reserve_refund).
        if amount is not None:
            explicit_amount = _parse_amount(amount, order.currency)
            if explicit_amount != quantize_money(expired.amount):
                raise RefundRefused(
                    "Idempotency-Key was used with a different amount",
                    code="conflict",
                )

        try:
            receipt = _recover_and_settle(
                expired=expired,
                order=order,
                echo_pk=echo_pk,
                # The provider record's attempt note is the exact ownership
                # proof; without it the echo is adopted only when no other
                # attempt could have issued it (decided under the order lock).
                echo_owned_by_note=(
                    echo_gateway_id is not None and _record_is_owned_by(record, expired)
                ),
                gateway_refund_id=gateway_refund_id,
                request=request,
                source=source,
                on_settled=on_settled,
            )
        except _ExpiredRowChanged:
            detail = "the expired row changed concurrently during verification"
            _audit_expired_reopen_blocked(request, expired, order, detail, source)
            raise RefundGatewayError(detail) from None
        except _EchoNotAdoptable as exc:
            # task: PR299-r5-ownership -- the echo is not this attempt's (or is
            # gone): adopting it would settle this row with another attempt's
            # money and mark the held intent PROCESSED without paying its own
            # remainder. Reopen under the row-derived key, which the provider
            # dedupes if this attempt already paid.
            logger.info(
                "Refund %s (order %s): echo %s cannot be attributed to this "
                "attempt (%s; note %r); reopening under the row-derived key.",
                expired.pk,
                order.pk,
                echo_gateway_id,
                exc,
                _record_attempt_note(record),
            )
            return None, True
        return receipt, True

    # Exists at the provider but not cleanly settleable from this fetch
    # (still pending there, or amount/currency/payment does not bind to the
    # local row): minimal safe attach — keep FAILED, record the gateway id
    # when it is free, and surface ambiguous rather than reopening.
    if (
        gateway_refund_id
        and expired.gateway_refund_id != gateway_refund_id
        and not Refund.objects.filter(gateway_refund_id=gateway_refund_id)
        .exclude(pk=expired.pk)
        .exists()
    ):
        Refund.objects.filter(pk=expired.pk, status=Refund.Status.FAILED).update(
            gateway_refund_id=gateway_refund_id,
            updated_at=timezone.now(),
        )
    detail = (
        f"gateway refund {gateway_refund_id} exists at the provider "
        f"(status {record.status!r}) but does not cleanly bind to the "
        f"expired row"
    )
    _audit_expired_reopen_blocked(request, expired, order, detail, source)
    raise RefundGatewayError(detail)


def _gateway_refund_key(refund):
    """The provider idempotency key and attempt note for one refund row.

    Derived from the row alone, so every retry of the same row presents the
    same key (the provider collapses them) and the key doubles as the
    provider-visible note reconciliation correlates a refund to its attempt
    with. The ``-order-<id>`` tail keeps it inside Razorpay's documented
    alphabet floor (>=10 chars of [A-Za-z0-9_-]) for low row numbers.
    """
    return f"refund-{refund.pk}-order-{refund.order_id}"


def _record_attempt_note(record):
    """The attempt note the provider stored on a refund record, if any."""
    raw = getattr(record, "raw", None)
    notes = raw.get("notes") if isinstance(raw, dict) else None
    note = notes.get(REFUND_ATTEMPT_NOTE) if isinstance(notes, dict) else None
    return note if isinstance(note, str) else None


def _record_is_owned_by(record, refund):
    """True only when the provider record's attempt note names ``refund``.

    The note is the row-derived key sent with the refund call; it is the one
    provider-side identity that tells two same-amount attempts apart, so an
    absent or different note means the record cannot be attributed here.
    """
    return _record_attempt_note(record) == _gateway_refund_key(refund)


def _echo_may_belong_to_another(order, echo, *, exclude_pk):
    """True when another attempt on ``order`` could be the refund ``echo`` names.

    Any attempt that committed a gateway call may own it - not only a live
    PENDING row: a FAILED ``reconcile_required`` attempt (swept) may have
    moved money exactly like a pending call, and its echo must not be
    credited to a different row. Rows with a known gateway id are decided by
    that id; the rest use amount plus the committed attempt time. A PROCESSED
    row settled under a different id cannot own the echo.
    """
    others = (
        Refund.objects.filter(order=order)
        .exclude(pk__in=[exclude_pk, echo.pk])
        .filter(
            Q(gateway_refund_id__isnull=False) | Q(gateway_attempted_at__isnull=False)
        )
        .order_by("pk")
    )
    for other in others:
        if other.gateway_refund_id:
            if other.gateway_refund_id == echo.gateway_refund_id:
                return True
            continue
        if other.status == Refund.Status.PROCESSED:
            continue
        if other.gateway_attempted_at is None:
            continue
        if quantize_money(other.amount) != quantize_money(echo.amount):
            continue
        if echo.created_at >= other.gateway_attempted_at:
            return True
    return False


def _execute_reservation(reservation, request, *, source, on_settled):
    """Gateway call + settlement for one committed PENDING reservation.

    This is the tail of :func:`issue_refund`, shared verbatim with
    :func:`execute_reserved_refund` so the synchronous writer and the
    durable-enqueue worker cannot drift about refusal/ambiguous handling.
    ``reservation`` must already be committed PENDING; the gateway key is
    derived from its row, so any re-execution presents the same key.
    """
    order = reservation.order
    refund = reservation.refund
    amount = refund.amount
    order_id = order.pk

    # Durable attempt evidence BEFORE the request can leave: if the process
    # dies after this commit, the sweep sees a possibly-moved attempt instead
    # of treating the row as an untouched reservation. The conditional update
    # also refuses the call when another writer already settled or swept the
    # row: the reservation is no longer this attempt's to spend.
    try:
        attempted = Refund.objects.filter(
            pk=refund.pk, status=Refund.Status.PENDING
        ).update(gateway_attempted_at=timezone.now(), reconciled_absent_at=None)
    except DatabaseError:
        # task: PR356-r4 -- the claim committed but nothing reached the
        # provider: release this attempt's claim so a retry re-claims and
        # issues the refund instead of silently no-oping until the lease
        # lapses. A claim another writer owns is untouched (CAS).
        _release_claim(refund, reservation.claim_token)
        raise
    if attempted != 1:
        raise RefundRefused(
            "The refund reservation is no longer PENDING; the gateway was not called",
            code="conflict",
        )

    try:
        # Outside every transaction and outside the order lock. The gateway
        # key is derived from the reservation row, so a retry of the SAME row
        # presents the same key even if the response to the first call was
        # lost, and the provider can collapse it rather than pay twice. It
        # also rides the request as a note, so reconciliation can attribute a
        # provider refund to this attempt without guessing from its amount.
        if refund.gateway_refund_id:
            # A prior execution already received the provider's refund id but
            # could not settle (the marker written by the settle handler
            # below); finish that settlement instead of calling the provider
            # a second time.
            gateway_refund_id = refund.gateway_refund_id
        else:
            gateway_refund_id = refund_payment(
                payment_id=order.razorpay_payment_id,
                amount=amount,
                idempotency_key=_gateway_refund_key(refund),
                currency=order.currency,
            )
    except RefundGatewayRefused as exc:
        # Definitive provider refusal: no money moved, so release the
        # reservation in its own committed transaction (never a rollback of
        # the attempt) and record why. The subclass is caught first so this
        # branch cannot be swallowed by the ambiguous handler below.
        with transaction.atomic():
            updated = _transition_refund(
                refund,
                Refund.Status.FAILED,
                expected_from=Refund.Status.PENDING,
                failure_code=Refund.FailureCode.PROVIDER_REFUSED,
                reserved_until=None,
                expected_claim_token=reservation.claim_token,  # PR193-delta2
                claim_token=None,
            )
            if updated != 1:
                # Settlement/state divergence: this writer owns the only path
                # that should be moving a PENDING row here. Money did not
                # move, so the RESERVATION is still released above only if it
                # matched; make the divergence loud rather than silent.
                logger.critical(
                    "Refund %s was refused at the gateway but its reservation "
                    "was not PENDING when settling FAILED (matched %s rows).",
                    refund.pk,
                    updated,
                )
            try:
                # savepoint: audit failure must not roll back the money move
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
                # The FAILED row is the money invariant; losing the audit
                # insert must not roll that back into a live reservation.
                logger.exception(
                    "Failed to record the audit trail for refused refund %s.",
                    refund.pk,
                )
            # #186: mirror to the AuditEvent ledger the audit page reads
            # (own savepoint, same reasoning as the LogEntry above).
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
                        source=_audit_source(source, request),
                    )
            except Exception:
                logger.exception(
                    "Failed to record AuditEvent for refused refund %s.",
                    refund.pk,
                )
        # The provider's own text goes to the log; the caller gets the fact
        # and nothing about the provider's internals. The attempt's PENDING
        # row is deliberately left alone: it is what reconciliation reads.
        logger.warning(
            "Refund gateway refusal for refund %s (order %s, amount %s): %s",
            refund.pk,
            order_id,
            amount,
            exc,
        )  # task: T-20261118-008
        raise
    except RefundGatewayError as exc:
        # AMBIGUOUS: the call may have reached the provider and money may have
        # moved. Do NOT touch the row: it stays PENDING with the exact
        # reserved_until it was committed with, so the reservation continues
        # to block a second refund of the same money until it lapses. The
        # sweep command records a lapse later; only then may the balance be
        # reused. The audit trail records that the outcome is unknown.
        held_until = refund.reserved_until
        logger.warning(
            "Refund gateway outcome UNKNOWN for refund %s (order %s, "
            "amount %s): %s. Reservation is held until %s and the row stays "
            "PENDING for reconciliation.",
            refund.pk,
            order_id,
            amount,
            exc,
            held_until,
        )
        try:
            # savepoint: audit failure must not disturb the held reservation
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
        # #186: mirror to the AuditEvent ledger the audit page reads (own
        # savepoint: an audit failure must not disturb the held reservation).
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
                        "held_until": (
                            str(held_until) if held_until is not None else None
                        ),
                    },
                    source=_audit_source(source, request),
                )
        except Exception:
            logger.exception(
                "Failed to record AuditEvent for the unknown-outcome refund %s.",
                refund.pk,
            )
        # task: PR193-delta2 -- release only our claim; reserved_until is NOT
        # renewed, so the sweep still expires this attempt on schedule.
        if reservation.claim_token is not None:
            Refund.objects.filter(
                pk=refund.pk, claim_token=reservation.claim_token
            ).update(claim_token=None, updated_at=timezone.now())
        raise

    # Deadlock retry (#115) wraps only the settlement txn — placed after the
    # gateway call above, so a settle retry never re-calls the gateway.
    try:
        return with_deadlock_retries(
            _settle_refund,
            reservation=reservation,
            gateway_refund_id=gateway_refund_id,
            request=request,
            source=source,
            on_settled=on_settled,
            attempts=3,
        )
    except OperationalError as exc:
        # The provider moved the money and its id is known; only the local
        # settle failed. Keep the id on the row and release the claim so a
        # retry (or the webhook/sweep) can finish without a second gateway
        # call, and never let the caller report success for a PENDING row.
        if not _mark_settle_pending(refund, gateway_refund_id, reservation.claim_token):
            # Not even the marker could be kept: a retry cannot settle this
            # without the provider id, so fail loudly instead of retrying
            # into a no-op success; the lease+sweep reconciles the attempt.
            raise RefundRecoveryPending(
                f"refund {refund.pk} settled at the gateway "
                f"({gateway_refund_id}) but could not be recorded locally"
            ) from exc
        raise


def _mark_settle_pending(refund, gateway_refund_id, claim_token):
    """Keep a gateway-settled attempt recoverable after its settle failed.

    The provider moved the money and answered with ``gateway_refund_id``;
    only the local settlement transaction did not commit. The id on the
    PENDING row is the durable marker the refund webhook (it adopts the row
    by provider id) and the lease+sweep reconciliation read, and releasing
    our claim lets a retry finish the settlement without a second provider
    call. Best effort: when this write fails too, the claim and lease stay,
    so the sweep still owns the row.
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
    """task: PR356-r4 -- best-effort CAS release of a claim that never called out.

    Called when the attempt-evidence write itself failed: the provider was not
    called, so leaving the row claimed would turn every retry into a silent
    no-op until the lease lapses. The CAS keeps another writer's claim intact;
    a failure here leaves the lease+sweep owning the row, as for any dead claim.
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


def issue_refund(
    request,
    *,
    order_id,
    amount=None,
    reason="",
    idempotency_key=None,
    source="API",
    on_settled=None,
):
    """Issue a refund against a captured payment - the one writer.

    ``request`` supplies both the actor (``refund.actor``) and the audit
    actor, so the row and its privileged-action record can never name
    different people. ``amount`` may be ``None`` (refund the remaining
    balance) or any value the API accepted before; it is parsed and
    quantized here so every caller shares one money rule.

    Durability boundary: :func:`reserve_refund` commits the PENDING
    reservation (and its ``reserved_until``) in its own transaction, the
    gateway call runs outside every transaction, and the outcome is applied
    in a short atomic block of its own. The settlement itself (row lock plus
    writes) lives in :func:`_settle_refund`; the gateway call runs before it,
    outside every transaction, so no function mixes the row lock with a
    network call. Two concurrent refunds therefore
    cannot both pass the balance gate while one is in flight. A definitive
    gateway refusal releases the reservation and records FAILED; an
    ambiguous outcome neither rolls the attempt away nor releases anything -
    the row stays PENDING exactly as reserved until reconciliation or the
    sweep. In both failure cases the payment dimension, ``refunded_at`` and
    the successful-refund audit record are never reached.

    ``on_settled(receipt)`` is called inside the settlement transaction
    after the PROCESSED write and the order's payment-dimension move, under
    a SAVEPOINT of its own, so a caller (the refund-request admin flow) can
    flip its own record with the money while a hook failure - including a
    SQL failure PostgreSQL would otherwise use to abort the settlement
    transaction - rolls back only the hook.

    Idempotent-safe twice over: an ``idempotency_key`` collapses a PROCESSED
    retry onto the refund it already produced (no second gateway call),
    refuses a PENDING retry as "in progress", and retries a FAILED row in
    place with a stable derived gateway key. The key is REQUIRED, because
    every production surface names one operator action that must never move
    the same money twice.

    Raises :class:`RefundRefused` for every domain refusal (no reason, no
    refundable balance, an uncaptured payment, a non-money or over-large
    amount, an unknown order, a key conflict), :class:`RefundGatewayRefused`
    when the provider explicitly refused (row FAILED, reservation released),
    and :class:`RefundGatewayError` when the provider's outcome is unknown
    (row left PENDING with its reservation held so a possibly-moved refund
    is not issued twice).
    """
    # A programming error, not a domain refusal: a production caller without
    # an operator action id cannot promise "never twice", so it is refused
    # before any database work.
    idempotency_key = (
        idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    )
    if not idempotency_key:
        raise ValueError(
            "issue_refund requires an operator action id (idempotency_key)"
        )

    reason = (reason or "").strip() if isinstance(reason, str) else ""
    if not reason:
        # A refund is a financial action the reconciliation trail has to
        # explain later, so the operator's words are required input, not an
        # optional nicety (the admin cancel path asks for the same reason).
        raise RefundRefused("A refund reason is required", code="invalid")

    # Expired-reservation reopen verification, outside every lock: a
    # reservation_expired row may trace to a lost gateway response that
    # already moved money, so it is never reopened blind (see helper).
    verified_receipt, expired_reopen_verified = _verify_expired_reopen(
        request=request,
        order_id=order_id,
        idempotency_key=idempotency_key,
        source=source,
        on_settled=on_settled,
        amount=amount,
    )
    if verified_receipt is not None:
        _raise_if_settle_overdrawn(verified_receipt)  # task: PR193-delta4
        return verified_receipt

    reservation = reserve_refund(
        request,
        order_id=order_id,
        amount=amount,
        reason=reason,
        idempotency_key=idempotency_key,
        expired_reopen_verified=expired_reopen_verified,
    )
    if reservation.replayed:
        return RefundReceipt(
            refund=reservation.refund,
            order=reservation.order,
            replayed=True,
        )
    receipt = _execute_reservation(
        reservation, request, source=source, on_settled=on_settled
    )
    _raise_if_settle_overdrawn(receipt)  # task: PR193-delta4
    return receipt


def execute_reserved_refund(request, *, refund_id, source="API", on_settled=None):
    """Execute one already-committed PENDING reservation (worker entry, PR193-delta2).

    Exclusivity: a short transaction (order lock, no gateway call inside)
    re-admits the row against the CURRENT balance excluding itself, resizes
    it down if the balance shrank, and CAS-claims ``claim_token`` — only the
    claim holder may call the gateway or settle; every later executor sees a
    non-NULL token and returns ``None`` with no provider call. The claim
    sets one lease ``reserved_until=max(existing, now+2*RAZORPAY_TIMEOUT+60s)``
    covering the call (reconcile cycles never renew it); a reservation
    already lapsed at claim is refused (returns ``None``) to sweep + #179.
    Raises the gateway taxonomy of :func:`issue_refund`, plus
    :class:`RefundRefused` when re-admission finds no balance left.
    """
    refund = Refund.objects.filter(pk=refund_id).first()
    if refund is None or refund.status != Refund.Status.PENDING:
        return None
    if refund.reserved_until is not None and refund.reserved_until <= timezone.now():
        return None  # lapsed: sweep -> FAILED reservation_expired -> #179 verify
    token = uuid.uuid4().hex
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=refund.order_id)
        row = Refund.objects.select_for_update().get(pk=refund.pk)
        if row.status != Refund.Status.PENDING:
            return None
        now = timezone.now()
        if row.reserved_until is not None and row.reserved_until <= now:
            return None
        # Same admission authority as reserve_refund: while another attempt on
        # this order may have moved money without a gateway id, no second
        # attempt may call the gateway.
        if Refund.unresolved_attempts(order, now=now, exclude_pk=row.pk).exists():
            raise RefundRefused(
                "This order has a refund attempt whose gateway outcome is "
                "unknown; reconcile it before refunding again",
                code="conflict",
            )
        # task: PR299-pair-identity -- an echo that may belong to another live
        # reservation has no identity: crediting it over-sizes this call (and
        # the competing attempt is then refused with nothing left to retry),
        # while ignoring it shrinks this intent for money already counted.
        # Defer instead of guessing; it is retried once that reservation
        # settles or this intent lapses (the sweep owns the lapsed case).
        others, unattributable = _echo_pairing(
            order,
            exclude_pks={row.pk},
            now=now,
            require_attempt_evidence=True,
        )
        if unattributable:
            logger.info(
                "Refund %s admission deferred for order %s: a keyless echo "
                "cannot be attributed to its reservation; retried once the "
                "reservation settles or this intent lapses.",
                row.pk,
                order.pk,
            )
            return None
        # PR193-delta3: one lease covering the gateway call, never shortened.
        lease_until = max(
            row.reserved_until or now,
            now + timedelta(seconds=2 * settings.RAZORPAY_TIMEOUT + 60),
        )
        claimed = Refund.objects.filter(
            pk=row.pk, status=Refund.Status.PENDING, claim_token__isnull=True
        ).update(claim_token=token, reserved_until=lease_until, updated_at=now)
        if claimed != 1:
            return None  # another executor owns the row (live claim)
        # task: PR299-worker -- an echo is already in refunded_total, so
        # subtracting both the echo and its reservation would resize this call
        # below the true remaining balance (the residual then waits for an
        # operator). An echo that commits after this admission is not seen:
        # the gateway call runs outside the lock, so the settle recheck
        # (_settle_refund) can still refuse an overdraw but cannot
        # top this attempt back up. An intent reserved while a paired echo was
        # live is still sized by Order.refundable_remaining (models.py:698),
        # which does not pair; this path only clamps down, never grows.
        # task: PR356-r3 -- a row already carrying the provider id was issued
        # at the gateway on an earlier attempt (the settle-timeout marker):
        # its amount is what the provider paid, so the retry must never
        # re-derive or resize it from a balance another refund shrank. This
        # admission only re-claims the row and finishes the settlement.
        issued = row.gateway_refund_id is not None
        available = (
            quantize_money(order.total_amount) - Refund.refunded_total(order) - others
        )
        if not issued:
            if available <= Decimal("0.00"):
                raise RefundRefused("Order has no refundable balance left")
            if quantize_money(row.amount) > available:
                # Re-admission resize: settle what is actually left, never stale.
                row.amount = available
                row.kind = Refund.Kind.FULL
                row.reserved_until = lease_until
                row.save(
                    update_fields=["amount", "kind", "reserved_until", "updated_at"]
                )
        row.claim_token = token
        row.reserved_until = lease_until
    return _execute_reservation(
        _Reservation(
            refund=row,
            order=order,
            remaining=available,
            replayed=False,
            claim_token=token,
            issued_at_gateway=issued,
        ),
        request,
        source=source,
        on_settled=on_settled,
    )


def apply_refund_to_payment(order, *, now=None):
    """Move ``order``'s payment dimension for one settled refund.

    The refund writer and the refund webhook both land here, so an
    out-of-band refund and a seam-issued refund leave the order in the same
    state: the resulting PROCESSED total decides ``refunded`` versus
    ``partially_refunded``, and ``refunded_at`` is stamped once. The machine's
    edge table is the gate, so an order whose payment state never reached
    captured money (pending, failed) is not advanced into a refund state by
    an event the provider should not have sent for it; the Refund row still
    records what the provider reported for reconciliation.

    Returns the field names the caller must persist (empty when the machine
    refuses the move), so the caller can keep one ``update_fields`` list.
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


def _echo_pairing(order, *, exclude_pks=(), now=None, require_attempt_evidence=False):
    """Pair active PENDING reservations with the keyless echoes of their money.

    A webhook echo and the local reservation it echoes are the SAME provider
    money: the echo is a PROCESSED row counted by ``refunded_total`` while the
    reservation still sits in ``reserved_total``. Only provider identity may
    release a reservation:

    * an exact ``gateway_refund_id`` match always pairs;
    * a reservation carrying a gateway refund id is never paired with a
      different echo - its identity contradicts it;
    * with ``require_attempt_evidence`` (worker admission, where a wrong pair
      over-sizes a call and starves the competing attempt), a reservation that
      never committed a gateway attempt (``gateway_attempted_at`` NULL) cannot
      own an echo - the provider has nothing of its to report - so it is never
      paired and never deferred on; an attempted call with no recorded id and
      an equal amount booked after it is *possible* but unprovable, so it
      pairs for accounting while ``unattributable`` says admission must defer.

    Settlement keeps the lenient default: the money already moved there, so
    an echo of equal amount is the best local attribution and a false
    overdraw refusal is worse than the guess (the settle recheck is loud).

    Returns ``(unrepresented_total, unattributable)`` where the total sums
    the reservations no echo represents.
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
                continue
            if echo.created_at < reservation.created_at:
                continue
            if require_attempt_evidence:
                if reservation.gateway_attempted_at is None:
                    # No provider call was ever committed for this
                    # reservation: the echo cannot be its money.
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


def _unrepresented_reserved_total(order, *, exclude_pks=(), now=None):
    """Active PENDING reservations whose money is not already in refunded_total.

    Thin reader over :func:`_echo_pairing` for callers that only need the
    number: an echo and its reservation are one provider money, so only the
    unpaired reservations deduct.
    """
    return _echo_pairing(order, exclude_pks=exclude_pks, now=now)[0]


def _settle_refund(
    *,
    reservation,
    gateway_refund_id,
    request,
    source,
    on_settled,
):
    """Apply a gateway-settled refund: row lock plus writes, no network call.

    One short settlement transaction: the money already moved at the
    provider, so the row becomes PROCESSED and the order's payment
    dimension/timestamp move with it. The hook (when supplied) and the
    audit record run inside it, each under its own SAVEPOINT.
    """
    refund = reservation.refund
    amount = refund.amount
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=reservation.order.pk)
        now = timezone.now()
        # PR193-delta3: claim ownership first, so a claim-lost settle never
        # deletes the webhook echo (below) before discovering it lost.
        if (
            reservation.claim_token is not None
            and not Refund.objects.filter(
                pk=refund.pk,
                status=Refund.Status.PENDING,
                claim_token=reservation.claim_token,
            ).exists()
        ):
            logger.info(
                "Refund %s settle dropped: worker claim token no longer owns "
                "the row; the owning path accounts for the money.",
                refund.pk,
            )
            current = Refund.objects.filter(pk=refund.pk).first()
            return RefundReceipt(refund=current or refund, order=order, replayed=True)
        # A webhook for this very refund may already have bound the provider
        # id to another row: the oldest same-amount pending reservation
        # (which need not be this attempt) or a fresh echo row. Coalesce
        # under the order lock before settlement writes the id, so the
        # unique constraint cannot reject a settlement whose money the
        # provider already moved: restore a wrongly adopted reservation to
        # PENDING (its own gateway call is still in flight) and drop a
        # fresh echo row, leaving the id on the attempt that called.
        echoed = (
            Refund.objects.filter(order=order, gateway_refund_id=gateway_refund_id)
            .exclude(pk=refund.pk)
            .first()
        )
        if echoed is not None:
            logger.critical(
                "Refund %s settled under gateway id %s already bound to "
                "refund %s by webhook; coalescing onto the settled attempt.",
                refund.pk,
                gateway_refund_id,
                echoed.pk,
            )
            if echoed.idempotency_key is not None:
                # Attested exemption: after #168 webhook rows are keyless
                # echoes (deleted below); a keyed PROCESSED echo is a prior
                # adoption whose own attempt settles here, so its PENDING
                # reservation is restored under coalesce attestation.
                _transition_refund(
                    echoed,
                    Refund.Status.PENDING,
                    expected_from=echoed.status,
                    attestation="coalesce_restore",
                    gateway_refund_id=None,
                    reserved_until=now + RESERVATION_TTL,
                    failure_code=None,
                    claim_token=None,  # task: PR193-delta2 restored row is reclaimable
                    updated_at=now,
                )
            else:
                echoed.delete()
        # PR193-delta4: balance recheck under order lock, counting each
        # gateway money once (a PROCESSED echo already represents its
        # still-PENDING reservation, so that reservation must not deduct
        # again). PR193-delta3: never exceed total.
        is_pending = Refund.objects.filter(
            pk=refund.pk, status=Refund.Status.PENDING
        ).exists()
        available = None
        if is_pending:
            reserved_others = _unrepresented_reserved_total(
                order,
                exclude_pks=(
                    {refund.pk, echoed.pk} if echoed is not None else {refund.pk}
                ),
                now=now,
            )
            available = (
                quantize_money(order.total_amount)
                - Refund.refunded_total(order)
                - reserved_others
            )
        # task: PR356-r3 -- a row already issued at the gateway under this
        # provider id moved exactly ``amount``: an over-total local balance
        # cannot un-move it, so it is settled and the post-settle total check
        # below stays loud. Failing it here would leave provider-paid money
        # unrecorded.
        if (
            is_pending
            and not reservation.issued_at_gateway
            and quantize_money(amount) > available
        ):
            overdrawn = _transition_refund(
                refund,
                Refund.Status.FAILED,
                expected_from=Refund.Status.PENDING,
                failure_code=Refund.FailureCode.SETTLE_OVERDRAWN,
                gateway_refund_id=gateway_refund_id,
                reserved_until=None,
                expected_claim_token=reservation.claim_token,
                claim_token=None,
                updated_at=now,
            )
            if overdrawn == 1:
                logger.critical(
                    "Refund %s settled at gateway %s but exceeds available "
                    "balance %s for order %s; FAILED settle_overdrawn, "
                    "operator review required.",
                    refund.pk,
                    gateway_refund_id,
                    available,
                    order.pk,
                )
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
                try:
                    # PR193-delta3: system actor has no LogEntry user_id.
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
                            source=_audit_source(source, request),
                        )
                except Exception:
                    logger.exception(
                        "Refund %s settle_overdrawn AuditEvent failed.",
                        refund.pk,
                    )
                return RefundReceipt(refund=refund, order=order, replayed=False)
        refund.order = order
        updated = _transition_refund(
            refund,
            Refund.Status.PROCESSED,
            expected_from=Refund.Status.PENDING,
            gateway_refund_id=gateway_refund_id,
            reserved_until=None,
            expected_claim_token=reservation.claim_token,  # PR193-delta2
            claim_token=None,
            updated_at=now,
        )
        if updated != 1 and reservation.claim_token is not None:
            # task: PR193-delta2 claim lost (settled/swept/reopened by another
            # path): drop this settle entirely -- no audit, payment move, emit.
            logger.info(
                "Refund %s settle dropped: worker claim token no longer owns "
                "the row; the owning path accounts for the money.",
                refund.pk,
            )
            current = Refund.objects.filter(pk=refund.pk).first()
            return RefundReceipt(refund=current or refund, order=order, replayed=True)
        if updated != 1:
            # The gateway moved the money; never drop the settlement on the
            # floor. Force whatever the row says now (attested) and make
            # the divergence loud; audit/payment/event below run only when
            # that conditional update actually transitions the row (#183).
            logger.critical(
                "Refund %s settled at the gateway but its reservation was not "
                "PENDING (matched %s rows); forcing PROCESSED with gateway id %s.",
                refund.pk,
                updated,
                gateway_refund_id,
            )
            current_status = (
                Refund.objects.filter(pk=refund.pk)
                .values_list("status", flat=True)
                .first()
            )
            forced = (
                _transition_refund(
                    refund,
                    Refund.Status.PROCESSED,
                    expected_from=current_status,
                    attestation="force_settle",
                    gateway_refund_id=gateway_refund_id,
                    reserved_until=None,
                    claim_token=None,
                    updated_at=now,
                )
                if current_status is not None
                else 0
            )
            if forced != 1:
                logger.critical(
                    "Refund %s could not be force-settled "
                    "(matched %s rows); no payment/audit/event written.",
                    refund.pk,
                    forced,
                )
                current_refund = Refund.objects.filter(pk=refund.pk).first()
                return RefundReceipt(
                    refund=current_refund or refund, order=order, replayed=False
                )

        refund = Refund.objects.get(pk=refund.pk)
        # #183 settle-time balance recheck: the flip already happened, so an
        # over-total PROCESSED sum is logged critical, never silently kept.
        settled_total = Refund.refunded_total(order)
        if settled_total > quantize_money(order.total_amount):
            logger.critical(
                "Refund %s settled but PROCESSED total %s now exceeds order "
                "%s total %s; operator review required.",
                refund.pk,
                settled_total,
                order.pk,
                order.total_amount,
            )
        # [R-8.16] The payment dimension and the business-event stamp move
        # together through the shared refund-settlement helper, so a seam
        # refund and a webhook-reported refund cannot disagree about what
        # "refunded" means. The machine edge was proved reachable by the
        # balance gate above; the helper asks it again at write time.
        payment_fields = apply_refund_to_payment(order, now=now)
        if payment_fields:
            order.save(update_fields=payment_fields)

        receipt = RefundReceipt(refund=refund, order=order, replayed=False)

        # Contract: the hook may fail, but it must never roll the settlement
        # back after the provider has moved money; _run_on_settled wraps it
        # in a SAVEPOINT and logs a failure.
        _run_on_settled(on_settled, receipt)

        # [6.12.6] Staff write: the privileged-action record the admin surface
        # would have left, naming the order and the money so the audit-log
        # route can answer "who refunded what" without joining the refund
        # row. It rides this same transaction. A failed audit INSERT is logged
        # loudly but must not roll back a settlement the provider already
        # made - the money invariant outranks the trail row. A system caller
        # (the reconciliation command, the held-capture auto-refund) has no
        # staff actor, so it gets no fake LogEntry — but its money move is
        # still recorded below as an actor-less AuditEvent (#186/Strix LOW:
        # system-settled refunds must reach the audit page too; the
        # reconciliation command's separate adopted event stays as the
        # record of how that settle was found).
        if getattr(request, "user", None) is not None:
            try:
                # savepoint: audit failure must not roll back the money move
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
        # #186: record on the AuditEvent ledger the audit page reads, for
        # every caller (actor None when system-driven), exactly once per
        # settlement (own savepoint, same reasoning as above).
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
                    source=_audit_source(source, request),
                )
        except Exception:
            logger.exception(
                "Refund %s settled (gateway %s) but its AuditEvent could "
                "not be written.",
                refund.pk,
                gateway_refund_id,
            )
        # Issue #110 R1/R2: durable refund.settled notification in this same
        # transaction (direct site, not the on-commit lifecycle hook, whose
        # crash window would lose the mail). Intent-first; cannot roll back.
        notifications.enqueue_durable(
            AuditEvent.EventType.REFUND_SETTLED,
            {
                "order": order,
                "refund_amount": f"{refund.amount} {order.currency}",
            },
            occurrence=gateway_refund_id,
        )
        emit(
            REFUND_SETTLED,
            LifecycleEvent(
                REFUND_SETTLED,
                order.pk,
                order.razorpay_payment_id,
                _minor_units(amount, order.currency),
                source,
            ),
        )

    return RefundReceipt(refund=refund, order=order, replayed=False)
