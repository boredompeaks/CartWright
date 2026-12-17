"""Payment: minting the gateway intent and the verify that turns it into money.
Both views run under ``select_for_update``, and ``verify_payment`` is the
lifecycle's point of no return; the sale itself (stock decrement, ledger rows,
coupon usage) belongs to ``orders.inventory.commit_order_sale``, shared with
the gateway webhook."""

import hashlib
import logging
import threading
import time
import uuid
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
    throttle_scope,
)
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle, SimpleRateThrottle

from cart.models import Cart
from common import notifications
from common.models import AuditEvent
from common.money import is_exact_minor_units, quantize_money, to_minor_units
from config.openapi import ERROR_ENVELOPE_REF, enum_ref_field

# verify_payment releases the holds create_order minted; the sale itself is
# ``orders.inventory.commit_order_sale``, shared with the gateway webhook.
from products.models import Product, StockReservation

from ..access import (
    GUEST_TOKEN_HEADER,
    guest_token,
    order_not_found,
    owns_order,
    resolve_owned_order,
)
from ..inventory import (
    CouponUsageExceeded,
    StockUnavailable,
    bind_held_capture,
    commit_order_sale,
    coupon_capture_eligible,
    with_deadlock_retries,
)
from ..lifecycle import (
    PAYMENT_CAPTURE_REFUSED,
    PAYMENT_VERIFIED,
    LifecycleEvent,
    emit,
)
from ..models import Coupon, Order, OrderStatusEvent
from ..provider import (
    ProviderMismatch,
    ProviderPaymentNotFound,
    ProviderSignatureRejected,
    ProviderUnavailable,
    fetch_order_intent_by_receipt,
    get_provider_adapter,
    validate_payment,
)

# Failed-verify audit trigger and payment-dimension transition gate.
from ..state import (
    PAYMENT_METHOD_COD,
    TRIGGER_PAYMENT_FAILED,
    TRIGGER_PAYMENT_VERIFY,
    payment_for_status,
    payment_transition_allowed,
)
from ..webhooks import _reconcile_after_commit, _reconcile_recorded_refunds

# Checkout owns the HTTP adapter for the shared maintenance policy.
from .checkout import _maintenance_gated, _maintenance_refusal

logger = logging.getLogger(__name__)

# Two-phase mint bounds (task: PR178-delta3): duplicate callers poll the
# sentinel briefly for the holder's id; a sentinel older than the stale
# bound is recovered by receipt fetch before any re-mint.
PAYMENT_MINT_POLL_SECONDS = 1.5
PAYMENT_MINT_STALE_SECONDS = 30
# task: PR178-delta5 -- a live holder renews started_at at this cadence, so
# stale means silent, never merely old while the provider call still runs.
PAYMENT_MINT_HEARTBEAT_SECONDS = PAYMENT_MINT_STALE_SECONDS // 3
PAYMENT_INTENT_ATTEMPTS = 3
_MINT_SENTINEL_FIELDS = [
    "payment_mint_token",
    "payment_mint_receipt",
    "payment_mint_started_at",
]


def _maintenance_gated_before_auth(view):
    """Answer the store-wide maintenance refusal before DRF authenticates.

    ``_maintenance_gated`` runs inside dispatch, after the permission classes,
    so an anonymous payment request is a 401 before the maintenance state is
    read. Maintenance is one store-wide answer, so this outer wrapper renders
    the same refusal first; the error-envelope middleware wraps it exactly as
    it wraps the inner one. task: T-20261206-005
    """

    @wraps(view)
    def guarded(request, *args, **kwargs):
        refusal = _maintenance_refusal()
        if refusal is None:
            return view(request, *args, **kwargs)
        refusal.accepted_renderer = JSONRenderer()
        refusal.accepted_media_type = JSONRenderer.media_type
        refusal.renderer_context = {}
        return refusal.render()

    return guarded


def _object_body(data):
    """The write body as a dict, or ``{}`` when it is not a JSON object. A
    non-object body has no ``.get``, so reading one would 500 both payment
    endpoints; inlined from ``cart.views`` to avoid an import cycle."""
    return data if isinstance(data, dict) else {}


class _GuestPaymentThrottle(SimpleRateThrottle):
    """Guest payment budget keyed by client IP plus the presented token.

    The account budget stays the ``payment`` scope; this scope only bounds
    anonymous callers. Hashing the token keeps the credential itself out of
    cache keys and anything that dumps them. (task: T-20261120-008)
    """

    scope = "guest_payment"

    def get_cache_key(self, request, view):
        if request.user.is_authenticated:
            return None
        digest = hashlib.sha256(guest_token(request).encode("utf-8")).hexdigest()
        return self.cache_format % {
            "scope": self.scope,
            "ident": f"{self.get_ident(request)}:{digest}",
        }


class _AnonymousVerifyThrottle(SimpleRateThrottle):
    """Anonymous verify budget keyed by client IP alone.

    task: T-20261206-002
    ``_GuestPaymentThrottle`` includes the presented token in its key, so
    varying or omitting that header would mint a fresh budget per request and
    defeat verification throttling. Verification is the unauthenticated
    brute-force surface, so it also gets a token-independent IP budget.
    """

    scope = "guest_verify"

    def get_cache_key(self, request, view):
        if request.user.is_authenticated:
            return None
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }


class _AuthenticatedVerifyThrottle(SimpleRateThrottle):
    """Authenticated verify budget keyed by account pk (#111 residual).

    Both guest throttles above return ``None`` for a logged-in caller, so
    verify -- which now pays a provider fetch per attempt -- had no budget
    at all for accounts. This reuses the existing ``payment`` rate config
    (``PAYMENT_THROTTLE_RATE``, settings.py) under a per-account key: a
    separate bucket from the scoped intent-create budget (DRF's
    ``ScopedRateThrottle`` already keys intent creation by user pk, so
    create needs no new throttle), and anonymous callers stay governed by
    the two guest scopes above, unchanged.
    """

    scope = "payment"

    def get_cache_key(self, request, view):
        if not request.user.is_authenticated:
            return None
        return self.cache_format % {
            "scope": self.scope,
            "ident": f"user:{request.user.pk}",
        }


def _owned_order_by_gateway(request, razorpay_order_id):
    """The caller's own order bound to this gateway id, or ``None``.

    A gateway id alone proves nothing: the same ownership rule as the payment
    seams decides before the failed-attempt write can touch a row.
    """
    order = (
        Order.objects.select_for_update()
        .filter(razorpay_order_id=razorpay_order_id)
        .first()
    )
    if order is None:
        return None
    return order if owns_order(request, order) else None


def _owned_claim(request, order_id, gateway_order_id):
    """The caller's own order named by either claim, or ``None``.

    task: T-20261206-002
    Verification's audit trail must not be writable by an unowned caller. This
    resolves the same owner-scoped claim before any audit row is written; an
    unknown or foreign order is not a claim the caller may record against.
    """
    if order_id not in (None, ""):
        try:
            return resolve_owned_order(request, order_id)
        except Order.DoesNotExist:
            pass
    if gateway_order_id:
        return _owned_order_by_gateway(request, gateway_order_id)
    return None


def _audit_claim_allowed(request, owned_order):
    """Whether a verify audit row may be written for this caller.

    task: T-20261206-002
    An authenticated account is an identified actor and may have its own
    failed attempt recorded. An anonymous caller must first prove ownership
    of the order; a random guest token is not an audit-write capability.
    """
    return request.user.is_authenticated or owned_order is not None


def _record_verify_audit(request, owned_order, event_type, detail):
    """Write a verify audit row only for an identified/owned caller.

    task: T-20261206-002
    """
    if not _audit_claim_allowed(request, owned_order):
        return
    AuditEvent.record(event_type, actor=request.user, detail=detail)


def _legacy_intent_minor_units(order):
    """The provider amount ``order``'s current intent represents.

    task: T-20261206-002
    ``razorpay_order_minor_units`` records intents created after the marker
    existed and is returned as-is. A NULL marker is a legacy *reconstruction*,
    not a conversion: the intent really was minted at the 2-dp x100 scale, so
    replaying that arithmetic is what identifies it. It stays correct for
    two-decimal currencies and is exactly the mis-scaled case the capture
    webhook refuses for any other exponent; switching it to ``to_minor_units``
    would make a mis-scaled legacy JPY intent look reusable.
    """
    if order.razorpay_order_minor_units is not None:
        return order.razorpay_order_minor_units
    return int(quantize_money(order.total_amount) * 100)


def _expected_minor_units(order):
    """The amount the webhook would require for ``order``, or ``None``.

    task: T-20261206-002
    Mirrors ``_apply_captured``: the order's currency exponent is the scale,
    and a total that is not an exact whole number of minor units has no
    capturable amount at all.
    """
    if not is_exact_minor_units(order.total_amount, order.currency):
        return None
    return to_minor_units(order.total_amount, order.currency)


def _reference_mismatch_response(request, order, gateway_order_id, payment_id):
    """The refusal for a gateway order id that is not this order's.

    task: T-20261206-002
    """
    AuditEvent.record(
        AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
        actor=request.user,
        order=order,
        detail={
            "claimed_razorpay_order_id": gateway_order_id,
            "razorpay_payment_id": payment_id,
        },
    )

    logger.warning(
        "Payment verify failed: order %s is bound to gateway order %s, not %s",
        order.id,
        order.razorpay_order_id,
        gateway_order_id,
    )

    return Response(
        {"error": "Payment does not belong to this order"},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _amount_scale_rejection(request, order, payment_id):
    """The refusal when the intent's minor units are not the order's, or None.

    task: T-20261206-002
    The capture webhook compares the raw provider amount; this applies the
    same scale to the amount the order's intent represents.
    """
    expected_minor_units = _expected_minor_units(order)
    intent_minor_units = _legacy_intent_minor_units(order)
    if expected_minor_units is not None and intent_minor_units == expected_minor_units:
        return None

    AuditEvent.record(
        AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
        actor=request.user,
        order=order,
        detail={
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": payment_id,
            "reason": "amount_scale_mismatch",
            "expected_minor_units": expected_minor_units,
            "intent_minor_units": intent_minor_units,
        },
    )

    logger.warning(
        "Payment verify failed: order %s intent amount %s does not "
        "match the expected minor units %s",
        order.id,
        intent_minor_units,
        expected_minor_units,
    )

    return Response(
        {"error": "Payment amount does not match this order"},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _claim_mint_sentinel(locked, token, receipt):
    # Conditional update, not save(): the sentinel carries no save-guard
    # semantics, and the caller holds the row lock (or re-checks the token).
    started_at = timezone.now()
    locked.payment_mint_token = token
    locked.payment_mint_receipt = receipt
    locked.payment_mint_started_at = started_at
    type(locked).objects.filter(pk=locked.pk).update(
        payment_mint_token=token,
        payment_mint_receipt=receipt,
        payment_mint_started_at=started_at,
    )


def _sentinel_is_stale(locked):
    return locked.payment_mint_started_at is None or (
        locked.payment_mint_started_at
        <= timezone.now() - timedelta(seconds=PAYMENT_MINT_STALE_SECONDS)
    )


def _mint_phase_a(*, order_pk, amount, receipt, token):
    """Short locked decision: reuse / holder / wait / stale / unpayable.

    task: PR178-delta3 -- the row lock is held only for this claim check,
    never across the provider call in ``_create_and_finalize_mint``.
    """
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order_pk)
        if locked.status != "pending":
            return ("unpayable", None)
        if locked.razorpay_order_id and _legacy_intent_minor_units(locked) == amount:
            return ("reuse", locked.razorpay_order_id)
        if locked.payment_mint_token:
            if not _sentinel_is_stale(locked):
                return ("wait", locked.payment_mint_receipt)
            if locked.payment_mint_receipt == receipt:
                return ("stale", locked.payment_mint_token)
        _claim_mint_sentinel(locked, token, receipt)
        return ("holder", token)


def _finalize_mint(
    request, *, order_pk, amount, receipt, owner_token, gateway_id, recovered=False
):
    """Store the minted id under a short lock; our sentinel token must match.

    task: PR178-delta3 -- a cancelled order keeps the id for auditability
    (sentinel cleared, audit voided) but is never handed out as payable.
    Bounded IntegrityError retries reuse this mint, never re-mint.
    Returns the gateway id, or a refusal Response.
    """
    voided = False
    for attempt in range(PAYMENT_INTENT_ATTEMPTS):
        try:
            with transaction.atomic():
                locked = Order.objects.select_for_update().get(pk=order_pk)
                if (
                    locked.payment_mint_token != owner_token
                    or locked.payment_mint_receipt != receipt
                ):
                    if (
                        locked.razorpay_order_id
                        and _legacy_intent_minor_units(locked) == amount
                        and locked.status == "pending"
                    ):
                        return locked.razorpay_order_id
                    return Response(
                        {"error": "Payment intent creation was superseded; retry"},
                        status=status.HTTP_409_CONFLICT,
                    )
                voided = locked.status != "pending"
                locked.razorpay_order_id = gateway_id
                locked.razorpay_order_minor_units = amount
                locked.payment_mint_token = None
                locked.payment_mint_receipt = None
                locked.payment_mint_started_at = None
                locked.save(
                    update_fields=[
                        "razorpay_order_id",
                        "razorpay_order_minor_units",
                        *_MINT_SENTINEL_FIELDS,
                    ]
                )
                detail = {"razorpay_order_id": gateway_id, "amount_paise": amount}
                if voided:
                    detail.update(voided=True, reason="order_cancelled")
                if recovered:
                    detail["recovered"] = True
                AuditEvent.record(
                    AuditEvent.EventType.PAYMENT_INITIATED,
                    actor=request.user,
                    order=locked,
                    detail=detail,
                )
            break
        except IntegrityError:
            if attempt == PAYMENT_INTENT_ATTEMPTS - 1:
                existing = (
                    Order.objects.filter(pk=order_pk, razorpay_order_id=gateway_id)
                    .filter(status="pending")
                    .first()
                )
                if (
                    existing is not None
                    and _legacy_intent_minor_units(existing) == amount
                ):
                    return gateway_id
                raise
    if voided:
        return Response(
            {"error": "This order cannot be paid"}, status=status.HTTP_409_CONFLICT
        )
    return gateway_id


def _release_mint_sentinel(order_pk, token, receipt):
    """Clear our sentinel after a clean provider failure, if still ours."""
    Order.objects.filter(
        pk=order_pk, payment_mint_token=token, payment_mint_receipt=receipt
    ).update(
        payment_mint_token=None,
        payment_mint_receipt=None,
        payment_mint_started_at=None,
    )


def _renew_mint_sentinel(order_pk, token, receipt, stop):
    """Renew started_at while our provider call runs. task: PR178-delta5"""
    while not stop.wait(PAYMENT_MINT_HEARTBEAT_SECONDS):
        try:
            Order.objects.filter(
                pk=order_pk, payment_mint_token=token, payment_mint_receipt=receipt
            ).update(payment_mint_started_at=timezone.now())
        except Exception:  # noqa: BLE001 -- next beat retries; silence goes stale
            logger.warning("Payment mint heartbeat failed for order %s", order_pk)
        finally:
            connection.close()


def _create_and_finalize_mint(request, adapter, *, order, amount, receipt, token):
    """Provider call with NO lock held, then the short finalize. task: PR178-delta3"""
    stop = threading.Event()
    beat = threading.Thread(
        target=_renew_mint_sentinel,
        args=(order.pk, token, receipt, stop),
        daemon=True,
    )
    beat.start()
    try:
        gateway_id = adapter.create_order_intent(amount, order.currency, receipt)
    except Exception:
        _release_mint_sentinel(order.pk, token, receipt)
        logger.exception("Payment intent creation failed for order %s", order.id)
        raise
    finally:
        stop.set()
        beat.join(timeout=PAYMENT_MINT_HEARTBEAT_SECONDS)
    return _finalize_mint(
        request,
        order_pk=order.pk,
        amount=amount,
        receipt=receipt,
        owner_token=token,
        gateway_id=gateway_id,
    )


def _recover_stale_mint(
    request, adapter, *, order, amount, receipt, token, stale_token
):
    """Fetch-by-receipt before any re-mint; fail closed when unreadable.

    task: PR178-delta3 -- requests' timeout is per socket op (a trickling
    provider can exceed any total), so a stuck sentinel is resolved by
    asking the provider what exists for this receipt, never by guessing.
    Returns a gateway id, a refusal Response, or None to re-observe.
    """
    # task: PR178-delta6 -- baseline before fetch1, so a heartbeat renewal
    # during either fetch aborts takeover instead of being absorbed into it.
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        baseline_token = locked.payment_mint_token
        baseline_started_at = locked.payment_mint_started_at
    try:
        fetched = fetch_order_intent_by_receipt(
            adapter, receipt, amount, order.currency
        )
    except ProviderUnavailable as unavailable:
        return _mint_recovery_unavailable(
            request,
            order=order,
            stale_token=stale_token,
            receipt=receipt,
            unavailable=unavailable,
        )
    if fetched:
        return _finalize_mint(
            request,
            order_pk=order.pk,
            amount=amount,
            receipt=receipt,
            owner_token=stale_token,
            gateway_id=fetched,
            recovered=True,
        )
    # task: PR178-delta5 -- fetch-None alone never proves absence: takeover
    # needs a second empty fetch with the sentinel unchanged across both.
    try:
        fetched = fetch_order_intent_by_receipt(
            adapter, receipt, amount, order.currency
        )
    except ProviderUnavailable as unavailable:
        return _mint_recovery_unavailable(
            request,
            order=order,
            stale_token=stale_token,
            receipt=receipt,
            unavailable=unavailable,
        )
    if fetched:
        return _finalize_mint(
            request,
            order_pk=order.pk,
            amount=amount,
            receipt=receipt,
            owner_token=stale_token,
            gateway_id=fetched,
            recovered=True,
        )
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        if (
            locked.payment_mint_token != baseline_token
            or locked.payment_mint_token != stale_token
        ):
            return None
        # task: PR178-delta6 -- silent >30s holder completing later may leave an
        # untracked unpaid provider intent; never handed to client; reconcile lists captured only.
        claimed = Order.objects.filter(
            pk=locked.pk,
            payment_mint_token=baseline_token,
            payment_mint_receipt=receipt,
            payment_mint_started_at=baseline_started_at,
        ).update(
            payment_mint_token=token,
            payment_mint_receipt=receipt,
            payment_mint_started_at=timezone.now(),
        )
        if not claimed:
            return None
    return _create_and_finalize_mint(
        request, adapter, order=order, amount=amount, receipt=receipt, token=token
    )


def _mint_recovery_unavailable(request, *, order, stale_token, receipt, unavailable):
    """task: PR178-delta5 -- fail-closed 503+audit when receipt fetch is unreadable."""
    logger.warning(
        "Payment mint recovery unavailable for order %s (%s)", order.id, unavailable
    )
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        if locked.payment_mint_token != stale_token:
            return None
        AuditEvent.record(
            AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
            actor=request.user,
            order=locked,
            detail={"receipt": receipt, "reason": "mint_recovery_unavailable"},
        )
    return Response(
        {"error": "Payment intent creation is unavailable; please retry"},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


_GUEST_TOKEN_PARAM = OpenApiParameter(
    name=GUEST_TOKEN_HEADER,
    type=str,
    location=OpenApiParameter.HEADER,
    required=False,
    description="Guest order credential; required for an anonymous caller "
    "instead of a JWT.",
)
_CREATE_PAYMENT_REQUEST = inline_serializer(
    name="CreatePaymentRequest",
    fields={
        "order_id": serializers.IntegerField(),
    },
)
_CREATE_PAYMENT_RESPONSE = inline_serializer(
    name="CreatePaymentResponse",
    fields={
        "order_id": serializers.IntegerField(),
        "razorpay_order_id": serializers.CharField(),
        "amount": serializers.IntegerField(
            help_text="Provider amount in the currency's minor units."
        ),
        "amount_in_rupees": serializers.DecimalField(max_digits=10, decimal_places=2),
        "currency": serializers.CharField(),
        "key_id": serializers.CharField(allow_null=True),
    },
)
_VERIFY_PAYMENT_REQUEST = inline_serializer(
    name="VerifyPaymentRequest",
    fields={
        "order_id": serializers.IntegerField(),
        "razorpay_order_id": serializers.CharField(),
        "razorpay_payment_id": serializers.CharField(),
        "razorpay_signature": serializers.CharField(),
    },
)
_VERIFY_PAYMENT_RESPONSE = inline_serializer(
    name="VerifyPaymentResponse",
    fields={
        "message": serializers.CharField(),
        "order_id": serializers.IntegerField(),
        "status": enum_ref_field("OrderStatusEnum"),
        "razorpay_payment_id": serializers.CharField(),
    },
)


@extend_schema(
    request=_CREATE_PAYMENT_REQUEST,
    parameters=[_GUEST_TOKEN_PARAM],
    responses={
        200: _CREATE_PAYMENT_RESPONSE,
        400: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
        503: ERROR_ENVELOPE_REF,
    },
)
@_maintenance_gated_before_auth
@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([ScopedRateThrottle, _GuestPaymentThrottle])
@throttle_scope("payment")
@_maintenance_gated
def create_payment(request):

    body = _object_body(request.data)

    order_id = body.get("order_id")

    if not order_id:
        return Response(
            {"error": "order_id is required"}, status=status.HTTP_400_BAD_REQUEST
        )

    try:
        order = resolve_owned_order(request, order_id)

    except Order.DoesNotExist:
        return order_not_found()

    if order.status != "pending":
        return Response(
            {"error": "This order cannot be paid"}, status=status.HTTP_400_BAD_REQUEST
        )

    # F3: a COD order never mints a gateway intent - the cash is collected
    # at the door, so there is no provider charge to attempt here.
    if order.payment_method == PAYMENT_METHOD_COD:
        return Response(
            {"error": "This order is cash on delivery and needs no online payment"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Do not let a buyer pay an order whose coupon can no longer be captured
    # (a lapsed hold whose slot another checkout took, an exhausted limit, or
    # a coupon that is no longer valid). The capture gate remains the
    # authority; this keeps the gateway from taking money the store would
    # have to refuse and reconcile.
    if order.coupon_id is not None:
        coupon = order.coupon
        if coupon is not None and not coupon_capture_eligible(coupon, order):
            return Response(
                {"error": "The coupon is no longer valid"},
                status=status.HTTP_409_CONFLICT,
            )

    # A zero-decimal currency cannot charge a fractional total. Rounding it
    # would take a different amount than the order records and leave the
    # payment impossible to refund exactly, so the order needs repricing.
    if not is_exact_minor_units(order.total_amount, order.currency):
        return Response(
            {
                "error": "Order total is not a whole number of minor units; "
                "reprice it before payment"
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    adapter = get_provider_adapter()

    # The provider counts in the order currency's minor unit; the order row
    # carries the currency it was minted with, so a historical row is scaled
    # by its own exponent rather than an assumed two decimals.
    amount = to_minor_units(order.total_amount, order.currency)

    # Two-phase sentinel mint (task: PR178-delta3): the deterministic
    # receipt names this (order, amount) intent; phase A claims/reuses under
    # a short lock, the provider call runs unlocked, phase B stores under a
    # short lock. Duplicate callers poll the sentinel for the holder's id.
    receipt = f"order_{order.id}_{amount}"
    token = uuid.uuid4().hex
    razorpay_order_id = None
    deadline = time.monotonic() + PAYMENT_MINT_POLL_SECONDS
    delay = 0.05
    while True:
        action, value = _mint_phase_a(
            order_pk=order.pk, amount=amount, receipt=receipt, token=token
        )
        if action == "reuse":
            razorpay_order_id = value
            break
        if action == "unpayable":
            return Response(
                {"error": "This order cannot be paid"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if action == "holder":
            outcome = _create_and_finalize_mint(
                request,
                adapter,
                order=order,
                amount=amount,
                receipt=receipt,
                token=token,
            )
            if isinstance(outcome, Response):
                return outcome
            razorpay_order_id = outcome
            break
        if action == "stale":
            outcome = _recover_stale_mint(
                request,
                adapter,
                order=order,
                amount=amount,
                receipt=receipt,
                token=token,
                stale_token=value,
            )
            if isinstance(outcome, Response):
                return outcome
            if outcome is not None:
                razorpay_order_id = outcome
                break
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return Response(
                {"error": "Payment intent is being created; retry shortly"},
                status=status.HTTP_409_CONFLICT,
                headers={"Retry-After": "1"},
            )
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.25)

    return Response(
        {
            "order_id": order.id,
            "razorpay_order_id": razorpay_order_id,
            "amount": amount,
            "amount_in_rupees": order.total_amount,
            "currency": order.currency,
            "key_id": settings.RAZORPAY_KEY_ID,
        }
    )


def _amount_scale_guard(request, view, args, kwargs):
    """The decorator's decision, kept at module scope.

    task: T-20261206-002
    """
    body = _object_body(request.data)
    order_id = body.get("order_id")
    if order_id:
        try:
            order = resolve_owned_order(request, order_id)
        except Order.DoesNotExist:
            order = None
        if (
            order is not None
            and order.status == "pending"
            and not order.razorpay_payment_id
            and order.razorpay_order_id == body.get("razorpay_order_id")
        ):
            rejection = _amount_scale_rejection(
                request, order, body.get("razorpay_payment_id")
            )
            if rejection is not None:
                return rejection
    return view(request, *args, **kwargs)


def _amount_scale_gate(view):
    """Reject a legacy mis-scaled intent before the verify view runs.

    task: T-20261206-002
    This is a decorator so ``verify_payment`` keeps a single binding
    decision (the gateway reference) and its existing complexity ceiling.
    The caller must still prove ownership; an unowned request falls through
    to the view's uniform 404, and a reference mismatch falls through to the
    view's reference gate so the response order is unchanged.
    """

    @wraps(view)
    def guarded(request, *args, **kwargs):
        return _amount_scale_guard(request, view, args, kwargs)

    return guarded


def _mismatch_descriptor(mismatch):
    """The refusal descriptor for a provider mismatch. No DB writes.

    Holds follow the refusal kind (#86 N4): a definitive refusal releases
    the order's ACTIVE holds, so a claim the provider definitively disowns
    cannot keep gating availability; a transient refusal preserves them, so
    a retryable read failure does not strand a legitimate checkout. A
    fetched payment whose identity/amount/currency all bind but whose
    status is not yet captured (``status_not_captured``) is transient — it
    may still capture via the webhook, and releasing its hold would hand
    the units to a rival before capture. A terminal fetched status instead
    releases (PR162-delta1).
    """
    return {
        "reason": mismatch.reason,
        "status_code": status.HTTP_400_BAD_REQUEST,
        "message": "Payment does not match this order",
        "release_holds": (
            mismatch.reason != "status_not_captured" or mismatch.terminal
        ),
    }


def _unavailable_descriptor():
    """The retryable refusal descriptor when no provider record was read."""
    return {
        "reason": "provider_unavailable",
        "status_code": status.HTTP_503_SERVICE_UNAVAILABLE,
        "message": "Payment confirmation is unavailable; please retry",
        "release_holds": False,
    }


def _fetch_provider_record(adapter, order, razorpay_payment_id):
    """Phase A of #111 two-phase confirm: fetch OUTSIDE any lock, write nothing.

    The provider call never runs under the order row lock (the #178
    precedent): the SDK timeout is per socket op, not a total bound, so a
    trickling provider could park the lock and its connection. Returns
    ``(record, refusal_descriptor_or_None)``; the record is retained even
    on a snapshot mismatch so the locked phase can re-decide purely, and a
    snapshot mismatch stays fail-closed there. The snapshot validate is
    pure binding against the unlocked row the caller already read.
    """
    try:
        record = adapter.fetch_payment_record(razorpay_payment_id)
    except ProviderUnavailable as unavailable:
        logger.warning(
            "Payment verify failed: provider read failed for order %s (%s)",
            order.id,
            unavailable,
        )
        return None, _unavailable_descriptor()
    except ProviderPaymentNotFound:
        return None, {
            "reason": "provider_payment_not_found",
            "status_code": status.HTTP_400_BAD_REQUEST,
            "message": "Payment does not match this order",
            "release_holds": True,
        }
    try:
        validate_payment(
            record,
            claimed_payment_id=razorpay_payment_id,
            expected_order_id=order.razorpay_order_id,
            expected_minor_units=_expected_minor_units(order),
            expected_currency=order.currency,
        )
    except ProviderMismatch as mismatch:
        return record, _mismatch_descriptor(mismatch)
    return record, None


def _locked_provider_refusal(record, refusal, order, razorpay_payment_id):
    """Phase B decision: the refusal for the locked row, or ``None`` to sell.

    Pure and fetch-free: a phase-A refusal stands, a missing record (the
    snapshot read raced the locked row) fails closed as retryable, and a
    present record is revalidated against the LOCKED total, currency and
    gateway binding — a repricing or rebinding since phase A therefore
    refuses here instead of selling at the stale snapshot. No writes.
    """
    if refusal is not None:
        return refusal
    if record is None:
        return _unavailable_descriptor()
    try:
        validate_payment(
            record,
            claimed_payment_id=razorpay_payment_id,
            expected_order_id=order.razorpay_order_id,
            expected_minor_units=_expected_minor_units(order),
            expected_currency=order.currency,
        )
    except ProviderMismatch as mismatch:
        return _mismatch_descriptor(mismatch)
    return None


def _provider_refusal_response(request, order, razorpay_payment_id, refusal):
    """Write the phase-B refusal on the locked row; return its response.

    #111: post-signature, pre-commit, and fail-closed — a mismatch answers
    400, a provider that cannot be read answers retryable 503, and every
    refusal leaves an audit row while writing no stock, coupon or status.
    The caller holds the order row lock inside its transaction and its
    pending/unbound gate has passed on that locked row, so a definitive
    refusal releases holds here -- never on a stale unlocked snapshot.
    """
    logger.warning(
        "Payment verify failed: order %s provider confirmation refused (%s)",
        order.id,
        refusal["reason"],
    )
    if (
        refusal["release_holds"]
        and order.status == "pending"
        and not order.razorpay_payment_id
    ):
        order.stock_reservations.filter(status=StockReservation.Status.ACTIVE).update(
            status=StockReservation.Status.RELEASED
        )
    AuditEvent.record(
        AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
        actor=request.user,
        order=order,
        detail={
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": razorpay_payment_id,
            "reason": refusal["reason"],
        },
    )
    emit(
        PAYMENT_CAPTURE_REFUSED,
        LifecycleEvent(
            PAYMENT_CAPTURE_REFUSED,
            order.pk,
            razorpay_payment_id,
            _expected_minor_units(order),
            refusal["reason"],
        ),
    )
    return Response({"error": refusal["message"]}, status=refusal["status_code"])


@extend_schema(
    request=_VERIFY_PAYMENT_REQUEST,
    parameters=[_GUEST_TOKEN_PARAM],
    responses={
        200: _VERIFY_PAYMENT_RESPONSE,
        400: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
        503: ERROR_ENVELOPE_REF,
    },
)
@_maintenance_gated_before_auth
@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes(
    [_GuestPaymentThrottle, _AnonymousVerifyThrottle, _AuthenticatedVerifyThrottle]
)
@_amount_scale_gate
# The gate runs before signature verification, order lookup or any write:
# a closed store records no payment attempt and confirms no order.
@_maintenance_gated
def verify_payment(request):

    body = _object_body(request.data)

    razorpay_order_id = body.get("razorpay_order_id")

    razorpay_payment_id = body.get("razorpay_payment_id")

    razorpay_signature = body.get("razorpay_signature")

    if not all([razorpay_order_id, razorpay_payment_id, razorpay_signature]):
        return Response(
            {"error": "Payment details are required"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # F3: mirror create_payment's COD refusal before any provider or
    # signature work - a COD order has no gateway payment to verify.
    claimed_id = body.get("order_id")
    if claimed_id:
        try:
            claimed = resolve_owned_order(request, claimed_id)
        except Order.DoesNotExist:
            claimed = None
        if claimed is not None and claimed.payment_method == PAYMENT_METHOD_COD:
            return Response(
                {"error": "This order is cash on delivery and needs no online payment"},
                status=status.HTTP_400_BAD_REQUEST,
            )

    adapter = get_provider_adapter()

    try:
        adapter.verify_payment_signature(
            {
                "razorpay_order_id": razorpay_order_id,
                "razorpay_payment_id": razorpay_payment_id,
                "razorpay_signature": razorpay_signature,
            }
        )

    except ProviderSignatureRejected:
        # The audit row is the structured record; the log line keeps it
        # greppable for an operator. Write it only after the claimed order
        # has been resolved through the ownership rule, so an anonymous
        # caller cannot use a random token to write audit rows.
        # task: T-20261206-002
        logger.warning(
            "Payment signature rejected (gateway order %s, payment %s)",
            razorpay_order_id,
            razorpay_payment_id,
        )

        # Mark the payment dimension failed while the order stays pending, so a
        # later verify can retry; the response is identical either way. The
        # gateway id alone is not ownership: only the row this caller owns may
        # be moved, so an account or guest token decides before the write.
        with transaction.atomic():
            claimed_order = _owned_claim(
                request, body.get("order_id"), razorpay_order_id
            )
            _record_verify_audit(
                request,
                claimed_order,
                AuditEvent.EventType.PAYMENT_SIGNATURE_REJECTED,
                {
                    "razorpay_order_id": razorpay_order_id,
                    "razorpay_payment_id": razorpay_payment_id,
                },
            )

            failed_order = _owned_order_by_gateway(request, razorpay_order_id)
            if (
                failed_order
                and failed_order.status == "pending"
                and not failed_order.razorpay_payment_id
                and payment_transition_allowed(failed_order.payment_status, "failed")
            ):
                failed_order.payment_status = "failed"
                failed_order.save(update_fields=["payment_status"])
                # Order status did not move, so the row records from == to;
                # the trigger names the failure and the actor stays NULL.
                OrderStatusEvent.objects.create(
                    order=failed_order,
                    from_status=failed_order.status,
                    to_status=failed_order.status,
                    actor=None,
                    trigger=TRIGGER_PAYMENT_FAILED,
                )

                # The failed attempt's holds are dead: release them in this same
                # transaction so they never become a sale.
                failed_order.stock_reservations.filter(
                    status=StockReservation.Status.ACTIVE
                ).update(status=StockReservation.Status.RELEASED)

        return Response(
            {"error": "Payment verification failed"}, status=status.HTTP_400_BAD_REQUEST
        )

    order_id = body.get("order_id")
    if not order_id:
        return Response(
            {"error": "order_id is required"}, status=status.HTTP_400_BAD_REQUEST
        )

    # Phase A (#111, #178 two-phase precedent): fetch the provider record
    # and validate it against the unlocked snapshot OUTSIDE any lock, so a
    # slow provider parks only this request. No DB writes happen here. A
    # snapshot already processed (or unowned/unknown) skips the fetch: the
    # locked phase below re-decides ownership/processed state, so a replay
    # answers from the locked row without a refetch and an unowned claim
    # takes the uniform 404 writing nothing.
    try:
        snapshot = resolve_owned_order(request, order_id)
    except Order.DoesNotExist:
        snapshot = None
    fetched_record, fetched_refusal = None, None
    if (
        snapshot is not None
        and snapshot.status == "pending"
        and not snapshot.razorpay_payment_id
    ):
        fetched_record, fetched_refusal = _fetch_provider_record(
            adapter, snapshot, razorpay_payment_id
        )

    with transaction.atomic():
        try:
            resolved = resolve_owned_order(request, order_id)
            order = Order.objects.select_for_update().get(pk=resolved.pk)
        except Order.DoesNotExist:
            # No FK target (the caller does not own it), so the claimed id
            # rides in detail. Anonymous callers write nothing: the ownership
            # check just failed, and a random guest token must not be an
            # audit-write capability. task: T-20261206-002
            _record_verify_audit(
                request,
                None,
                AuditEvent.EventType.PAYMENT_ORDER_NOT_FOUND,
                {"order_id": order_id},
            )

            logger.warning(
                "Payment verify failed: order %s not found for this caller",
                order_id,
            )

            return order_not_found()

        if order.status != "pending" or order.razorpay_payment_id:
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_ALREADY_PROCESSED,
                actor=request.user,
                order=order,
                detail={
                    "razorpay_order_id": razorpay_order_id,
                    "razorpay_payment_id": razorpay_payment_id,
                    "order_status": order.status,
                },
            )

            # Benign double-submit retry, so INFO: a WARNING would spam every
            # impatient re-click.
            logger.info(
                "Payment verify skipped: order %s already processed (%s)",
                order.id,
                order.status,
            )

            return Response(
                {"error": "This order has already been processed"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if order.razorpay_order_id != razorpay_order_id:
            return _reference_mismatch_response(
                request, order, razorpay_order_id, razorpay_payment_id
            )

        # Phase B (#111): the locked gates above (already-processed —
        # including a capture that landed during phase A — and the claimed
        # gateway reference) run first, then the phase-A record is
        # revalidated PURELY against this locked row: no second fetch and
        # no network under the lock, held only for these writes. A total,
        # currency or gateway change since phase A fails closed here
        # instead of selling at the stale snapshot; fetch-once is not
        # guaranteed (concurrent verifies may both fetch in phase A), but
        # the locked already-processed gate still commits exactly one sale.
        refusal = _locked_provider_refusal(
            fetched_record, fetched_refusal, order, razorpay_payment_id
        )
        if refusal is not None:
            return _provider_refusal_response(
                request, order, razorpay_payment_id, refusal
            )

        order_items = list(order.items.all())
        product_ids = [item.product_id for item in order_items]
        # Ascending id is a total lock order: an unordered ``id__in`` let the
        # plan pick a sequence, so two carts sharing products could deadlock.
        # Stock sufficiency is NOT pre-checked here any more (#108/#130
        # slice E): the legacy product count is frozen, so a raw-stock
        # pre-check would false-refuse restocked variants. The shared
        # sale writer re-checks variant ATS under lock and its
        # StockUnavailable branch below records the same stock-conflict
        # audit and held-for-refund bind with the variant figure.
        list(
            Product.objects.select_for_update()
            .filter(id__in=product_ids)
            .order_by("id")
            .values_list("id", flat=True)
        )

        # Lock the coupon on its own row: ``coupon`` is nullable, so a joined
        # FOR UPDATE becomes an outer join PostgreSQL rejects (SQLite hides it).
        coupon = None
        if order.coupon_id is not None:
            coupon = Coupon.objects.select_for_update().get(pk=order.coupon_id)
            now = timezone.now()
            if not coupon_capture_eligible(coupon, order, now=now):
                AuditEvent.record(
                    AuditEvent.EventType.PAYMENT_COUPON_INVALID,
                    actor=request.user,
                    order=order,
                    detail={
                        "coupon_id": coupon.pk,
                        "settlement": "held_for_refund",
                    },
                )

                # Same race shape as the stock conflict: INFO.
                logger.info(
                    "Payment verify failed: order %s coupon %s no longer valid",
                    order.id,
                    coupon.pk,
                )

                # Captured money over a refused coupon slot binds held for
                # refund (#86), exactly like the stock refusal above.
                bind_held_capture(
                    order,
                    gateway_payment_id=razorpay_payment_id,
                    amount_minor=_expected_minor_units(order),
                    source="verify_coupon",
                )

                return Response(
                    {"error": "The coupon is no longer valid"},
                    status=status.HTTP_409_CONFLICT,
                )

        # The ONE sale writer (holds -> CONVERTED, stock decrement, ledger),
        # shared with the webhook. It locks Order -> products id ASC ->
        # coupon and enforces canonical ATS as the late-capture backstop
        # behind the locked pre-checks above.
        try:
            with_deadlock_retries(commit_order_sale, order)
        except StockUnavailable as unavailable:
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_STOCK_CONFLICT,
                actor=request.user,
                order=order,
                detail={
                    "product_id": unavailable.product_id,
                    "requested": unavailable.requested,
                    "available": unavailable.available,
                    "settlement": "held_for_refund",
                },
            )

            logger.info(
                "Payment verify failed: order %s stock conflict "
                "(product %s requested %s, available %s)",
                order.id,
                unavailable.product_id,
                unavailable.requested,
                unavailable.available,
            )

            # The summed-demand backstop refused after capture: held (#86).
            bind_held_capture(
                order,
                gateway_payment_id=razorpay_payment_id,
                amount_minor=_expected_minor_units(order),
                source="verify_stock",
            )

            return Response(
                {"error": "An item is no longer available in the requested quantity"},
                status=status.HTTP_409_CONFLICT,
            )
        except CouponUsageExceeded as exceeded:
            # The pre-check above holds this same coupon row lock across the
            # sale writer, so this is defence in depth; answer exactly like
            # that refusal rather than surfacing a 500.
            AuditEvent.record(
                AuditEvent.EventType.PAYMENT_COUPON_INVALID,
                actor=request.user,
                order=order,
                detail={
                    "coupon_id": exceeded.coupon_id,
                    "settlement": "held_for_refund",
                },
            )

            logger.info(
                "Payment verify failed: order %s coupon %s is at its usage "
                "limit (%s/%s)",
                order.id,
                exceeded.coupon_id,
                exceeded.used_count,
                exceeded.usage_limit,
            )

            # Defence in depth refused after capture: held (#86), answered
            # exactly like the pre-check refusal above.
            bind_held_capture(
                order,
                gateway_payment_id=razorpay_payment_id,
                amount_minor=_expected_minor_units(order),
                source="verify_coupon",
            )

            return Response(
                {"error": "The coupon is no longer valid"},
                status=status.HTTP_409_CONFLICT,
            )

        # Coupon usage is not incremented here: ``commit_order_sale`` already
        # consumed it in this transaction under the same idempotent guard.

        # paid_at is this transition's business timestamp, written in the same
        # atomic block; the or-guard keeps it written exactly once.
        previous_status = order.status
        order.paid_at = order.paid_at or timezone.now()
        order.status = "confirmed"
        order.razorpay_payment_id = razorpay_payment_id
        # Payment dimension is captured by the same event in the SAME UPDATE,
        # after the sale commit above: one atomic row, so the edge check sees
        # the final tuple and status=confirmed with payment pending is never
        # persisted.
        order.payment_status = payment_for_status(
            "confirmed", payment_method=order.payment_method
        )
        order.save(
            update_fields=[
                "status",
                "razorpay_payment_id",
                "paid_at",
                "payment_status",
                "updated_at",
            ]
        )
        # Transition audit row rides the same block; no admin acts here, so the
        # actor stays NULL.
        OrderStatusEvent.objects.create(
            order=order,
            from_status=previous_status,
            to_status=order.status,
            actor=None,
            trigger=TRIGGER_PAYMENT_VERIFY,
        )

        if request.session.session_key:
            cart = Cart.objects.filter(session_id=request.session.session_key).first()
            if cart:
                cart.items.filter(product_id__in=product_ids).delete()

        # The gateway reconciliation and the order timeline each need their
        # event; both land inside the atomic block.
        AuditEvent.record(
            AuditEvent.EventType.PAYMENT_VERIFIED,
            actor=request.user,
            order=order,
            detail={
                "razorpay_order_id": razorpay_order_id,
                "razorpay_payment_id": razorpay_payment_id,
            },
        )
        AuditEvent.record(
            AuditEvent.EventType.ORDER_PAID,
            actor=request.user,
            order=order,
            detail={
                "order_id": order.id,
                "total_amount": str(order.total_amount),
            },
        )
        emit(
            PAYMENT_VERIFIED,
            LifecycleEvent(
                PAYMENT_VERIFIED,
                order.pk,
                razorpay_payment_id,
                _expected_minor_units(order),
                "verify_payment",
            ),
        )
        # Durable intent first, then enqueue (issue #110 R2): a failed
        # enqueue stays replayable and never rolls back this capture.
        notifications.enqueue_durable(
            AuditEvent.EventType.ORDER_PAID,
            {"order": order},
        )
        # Binding this payment id is what stranded early refund deliveries
        # were waiting for: reconcile them into the ledger now, inside the
        # capture transaction, exactly as the webhook success path does, so
        # no recorded refund stays invisible to the refundable balance.
        _reconcile_recorded_refunds(order, razorpay_payment_id)
        _reconcile_after_commit(razorpay_payment_id)

    return Response(
        {
            "message": "Payment verified successfully",
            "order_id": order.id,
            "status": order.status,
            "razorpay_payment_id": razorpay_payment_id,
        }
    )
