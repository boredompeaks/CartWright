"""Payment: minting the gateway intent and the verify that turns it into money.
Both views run under ``select_for_update``, and ``verify_payment`` is the
lifecycle's point of no return; the sale itself (stock decrement, ledger rows,
coupon usage) belongs to ``orders.inventory.commit_order_sale``, shared with
the gateway webhook."""

import hashlib
import logging
from functools import wraps

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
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

# verify_payment releases the holds create_order minted; the sale itself is
# ``orders.inventory.commit_order_sale``, shared with the gateway webhook.
from products.models import StockReservation, products

from ..access import guest_token, order_not_found, owns_order, resolve_owned_order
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
    confirm_payment,
    get_provider_adapter,
)

# Failed-verify audit trigger and payment-dimension transition gate.
from ..state import (
    TRIGGER_PAYMENT_FAILED,
    TRIGGER_PAYMENT_VERIFY,
    payment_for_status,
    payment_transition_allowed,
)

# Checkout owns the HTTP adapter for the shared maintenance policy.
from .checkout import _maintenance_gated, _maintenance_refusal

logger = logging.getLogger(__name__)

# The unique constraint on razorpay_order_id is the concurrency authority; the
# bounded loop turns a lost race into reuse of the winner's committed id.
PAYMENT_INTENT_ATTEMPTS = 3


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


def _stored_intent_minor_units(order):
    """The provider amount the order's current intent represents.

    task: T-20261206-002
    ``razorpay_order_minor_units`` records intents created after the marker
    existed. A NULL marker is the legacy x100 intent, which is still correct
    for two-decimal currencies and exactly the mis-scaled case the capture
    webhook refuses for any other exponent.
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
    intent_minor_units = _stored_intent_minor_units(order)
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

    # Intents created before the marker existed used 2-dp x100. That is
    # still the right amount for two-decimal currencies; for any other
    # exponent it is a legacy intent that must be replaced once, after which
    # the stored marker makes repeat calls reuse the replacement.
    legacy_amount = int(quantize_money(order.total_amount) * 100)
    stored_amount = (
        order.razorpay_order_minor_units
        if order.razorpay_order_minor_units is not None
        else legacy_amount
    )
    if order.razorpay_order_id and stored_amount == amount:
        razorpay_order_id = order.razorpay_order_id
    else:
        # Mint under the order row lock (#111 C2): the pre-check above is an
        # unlocked read, so two concurrent first-time calls could both pass
        # it and both mint a gateway order -- the loser then adopted the
        # winner's stored id at the locked write, but its gateway order was
        # already minted and orphaned (``created``, unpaid). Holding
        # ``select_for_update`` across check + mint + store serialises
        # first-time creation per order: the loser blocks, re-checks under
        # the lock, and reuses the winner's id with no second gateway call.
        # The receipt is deterministic per (order, minor units) so both
        # attempts name the same intent at the provider, and the adapter
        # bounds the call with ``RAZORPAY_TIMEOUT`` so the lock is held for
        # at most that long. Residual (LOCK_ACROSS_NETWORK, decision requested):
        # the timeout is per socket op, so a trickling provider can hold it past that. task: PR178-delta2
        # The installed SDK (2.0.1) documents no
        # create-order idempotency dedupe (unlike refunds'
        # ``X-Refund-Idempotency``), so a crash between mint and commit can
        # still leave one unpaid ``created`` orphan at the provider. A
        # save retry reuses the mint already made by this request rather
        # than minting again at the gateway.
        minted_order_id = None
        for attempt in range(PAYMENT_INTENT_ATTEMPTS):
            try:
                with transaction.atomic():
                    locked = Order.objects.select_for_update().get(pk=order.pk)
                    locked_amount = (
                        locked.razorpay_order_minor_units
                        if locked.razorpay_order_minor_units is not None
                        else int(quantize_money(locked.total_amount) * 100)
                    )
                    if locked.razorpay_order_id and locked_amount == amount:
                        razorpay_order_id = locked.razorpay_order_id
                        break
                    if minted_order_id is None:
                        try:
                            # Charge the currency the order was minted with,
                            # read off the row.
                            minted_order_id = adapter.create_order_intent(
                                amount,
                                order.currency,
                                f"order_{order.id}_{amount}",
                            )
                        except Exception:
                            # Log with the order reference, then re-raise to
                            # preserve the 500 semantics exactly; the atomic
                            # block rolls back with nothing written.
                            logger.exception(
                                "Payment intent creation failed for order %s",
                                order.id,
                            )
                            raise
                    razorpay_order_id = minted_order_id
                    locked.razorpay_order_id = razorpay_order_id
                    locked.razorpay_order_minor_units = amount
                    locked.save(
                        update_fields=[
                            "razorpay_order_id",
                            "razorpay_order_minor_units",
                        ]
                    )
                    AuditEvent.record(
                        AuditEvent.EventType.PAYMENT_INITIATED,
                        actor=request.user,
                        order=locked,
                        detail={
                            "razorpay_order_id": razorpay_order_id,
                            "amount_paise": amount,
                        },
                    )
                break
            except IntegrityError:
                # The savepoint rolled the violated write back, so the next
                # turn starts from committed state; the bound is a safety net.
                if attempt == PAYMENT_INTENT_ATTEMPTS - 1:
                    raise
                continue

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


def _provider_rejection(request, adapter, order, razorpay_payment_id):
    """The refusal when the provider's own record does not bind to ``order``.

    #111: post-signature, pre-commit, and fail-closed — a mismatch answers
    400, a provider that cannot be read answers retryable 503, and every
    refusal leaves an audit row while writing no stock, coupon or status.
    The confirm is bound to the order's stored gateway id; the claimed id's
    reference check still runs inside the sale transaction below.

    Holds follow the refusal kind (#86 N4): a definitive refusal releases
    the order's ACTIVE holds, so a claim the provider definitively disowns
    cannot keep gating availability; a transient refusal preserves them, so
    a retryable read failure does not strand a legitimate checkout. Two
    transient shapes preserve: the 503 read failure, and a fetched payment
    whose identity/amount/currency all bind but whose status is not yet
    captured (``status_not_captured``) — that payment may still capture via
    the webhook, and releasing its hold would hand the units to a rival
    before capture. A terminal fetched status instead releases (PR162-delta1).
    """
    detail = {
        "razorpay_order_id": order.razorpay_order_id,
        "razorpay_payment_id": razorpay_payment_id,
    }
    try:
        confirm_payment(
            adapter,
            razorpay_payment_id,
            claimed_payment_id=razorpay_payment_id,
            expected_order_id=order.razorpay_order_id,
            expected_minor_units=_expected_minor_units(order),
            expected_currency=order.currency,
        )
    except ProviderUnavailable as unavailable:
        reason = "provider_unavailable"
        logger.warning(
            "Payment verify failed: provider read failed for order %s (%s)",
            order.id,
            unavailable,
        )
        status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        message = "Payment confirmation is unavailable; please retry"
        release_holds = False
    except ProviderPaymentNotFound:
        reason = "provider_payment_not_found"
        status_code = status.HTTP_400_BAD_REQUEST
        message = "Payment does not match this order"
        release_holds = True
    except ProviderMismatch as mismatch:
        reason = mismatch.reason
        status_code = status.HTTP_400_BAD_REQUEST
        message = "Payment does not match this order"
        # PR162-delta1: terminal statuses can never capture again, so they
        # release like other definitive mismatches; retryable ones preserve.
        release_holds = mismatch.reason != "status_not_captured" or mismatch.terminal
    else:
        return None

    logger.warning(
        "Payment verify failed: order %s provider confirmation refused (%s)",
        order.id,
        reason,
    )
    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        if release_holds:
            locked.stock_reservations.filter(
                status=StockReservation.Status.ACTIVE
            ).update(status=StockReservation.Status.RELEASED)
        AuditEvent.record(
            AuditEvent.EventType.PAYMENT_REFERENCE_MISMATCH,
            actor=request.user,
            order=locked,
            detail={**detail, "reason": reason},
        )
        emit(
            PAYMENT_CAPTURE_REFUSED,
            LifecycleEvent(
                PAYMENT_CAPTURE_REFUSED,
                locked.pk,
                razorpay_payment_id,
                _expected_minor_units(locked),
                reason,
            ),
        )
    return Response({"error": message}, status=status_code)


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

    # The provider's own record must bind to this order before any sale can
    # commit (#111); an unowned/unknown claim skips the fetch and takes the
    # uniform 404 inside the transaction below, writing nothing.
    try:
        claimed_order = resolve_owned_order(request, order_id)
    except Order.DoesNotExist:
        claimed_order = None
    if claimed_order is not None:
        rejection = _provider_rejection(
            request, adapter, claimed_order, razorpay_payment_id
        )
        if rejection is not None:
            return rejection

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
            products.objects.select_for_update()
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
        order.save(update_fields=["status", "razorpay_payment_id", "paid_at"])
        # Payment dimension is captured by the same event, in a second
        # persistence of the locked row so both UPDATEs commit or roll back.
        order.payment_status = payment_for_status("confirmed")
        order.save(update_fields=["payment_status"])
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
        # Notification intent is written as an outbox row here, so no SMTP
        # socket opens; a failed enqueue is swallowed since money is captured.
        try:
            notifications.enqueue(
                AuditEvent.EventType.ORDER_PAID,
                {"order": order},
            )
        except Exception:
            logger.exception(
                "order.paid notification enqueue failed; payment stays "
                "confirmed order=%s",
                order.id,
            )

    return Response(
        {
            "message": "Payment verified successfully",
            "order_id": order.id,
            "status": order.status,
            "razorpay_payment_id": razorpay_payment_id,
        }
    )
