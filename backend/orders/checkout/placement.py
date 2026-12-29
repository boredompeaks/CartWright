"""Placing one order: validate, lock, price and write in one transaction."""

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from rest_framework import status
from rest_framework.response import Response

from cart.models import CartItem
from cart.services import claim_cart_lines, locked_cart
from common import notifications
from common.money import quantize_money
from shipping.pricing import (
    ShippingUnavailable,
)
from tax.policy import InvalidTaxInput, NoMatchingTaxRule, TaxRateUnavailable

from ..inventory import (
    StockUnavailable,
    lock_available_products,
    lock_product_rows,
)
from ..locking import lock_user
from ..models import Coupon, Order
from ..serializers import money_string
from ..state import PAYMENT_METHOD_COD
from ..tax import (
    TaxUnavailable,
    UnknownRegion,
    assert_order_tax_reconciles,
    record_tax_snapshot,
)
from .cart_lines import (
    cart_line_rejection,
    cart_snapshot_changed,
    resolve_checkout_cart,
    scan_cart_lines,
)
from .coupons import reserve_coupon, resolve_checkout_coupon
from .errors import (
    COUPON_LIMIT_MESSAGE,
    CodDisabled,
    CodTotalOverCap,
    CouponUsageUnavailable,
    TotalChanged,
)
from .inputs import (
    canonical_guest_email,
    expected_total,
    object_body,
    requested_payment_method,
    validate_checkout_payload,
)
from .pricing import (
    TAX_REFUSED_MESSAGE,
    price_order,
    resolve_adapter_amount,
    resolve_tax,
)
from .replay import (
    checkout_response,
    collapse_onto_duplicate,
    find_duplicate_pending_order,
    guest_replay_refused,
    remember_guest_order,
    replay_by_key,
    replay_placed_cod,
    replay_stale_cart,
    same_purchase,
)
from .writer import (
    bind_order_key,
    create_order_row,
    mint_order_reservations,
    record_order_status_event,
    record_order_trail,
    snapshot_order_items,
)

logger = logging.getLogger("orders.views.checkout")


# The locked cart no longer matches the snapshot: re-resolve, never order it.
_STALE_CART = object()


def place_order(request, idempotency_key, _stale_retried=False):

    body = object_body(request.data)

    # Trim once so validation, the quote and the stored row agree. copy() keeps a
    # QueryDict a QueryDict.
    if isinstance(body.get("pincode"), str):
        body = body.copy()
        body["pincode"] = body["pincode"].strip()

    # [R-1.13] Settle the owner once, so probe, key, row, event and holds agree. An
    # account ignores body guest_email; a row has exactly one owner.
    if request.user.is_authenticated:
        user = request.user
        guest_email = ""
        owner = {"user": user}
    else:
        user = None
        guest_email, rejection = canonical_guest_email(body)
        if rejection is not None:
            return rejection
        owner = {"user__isnull": True, "guest_email": guest_email}

    cart, cart_items, rejection = resolve_checkout_cart(request)
    if rejection is not None:
        replay = replay_placed_cod(request, user, owner, idempotency_key, cart, body)
        return replay or rejection

    rejection = validate_checkout_payload(body)
    if rejection is not None:
        return rejection

    payment_method, rejection = requested_payment_method(body)
    if rejection is not None:
        return rejection

    _shown, rejection = expected_total(body)
    if rejection is not None:
        return rejection

    (
        delisted,
        unavailable,
        subtotal_amount,
        unit_prices,
        line_variants,
        shape_rejection,
    ) = scan_cart_lines(cart_items)

    rejection = cart_line_rejection(delisted, unavailable, shape_rejection)
    if rejection is not None:
        return rejection

    coupon, discount_amount, rejection = resolve_checkout_coupon(
        body, cart, subtotal_amount
    )
    if rejection is not None:
        return rejection

    # Shipping is added later, so a replay never reprices an existing order.
    merchandise_total = subtotal_amount - discount_amount

    tax_policy, tax_lines, tax_error = resolve_tax(
        body, cart_items, unit_prices, line_variants
    )

    # Carrier HTTP runs here, before any lock is taken.
    cod_off = payment_method == PAYMENT_METHOD_COD and not settings.COD_ENABLED
    adapter_amount = (
        None
        if cod_off
        else resolve_adapter_amount(body, cart_items, merchandise_total, line_variants)
    )

    attempt = _Attempt(
        user=user,
        guest_email=guest_email,
        owner=owner,
        body=body,
        cart_items=cart_items,
        coupon=coupon,
        discount_amount=discount_amount,
        merchandise_total=merchandise_total,
        idempotency_key=idempotency_key,
        request=request,
        unit_prices=unit_prices,
        line_variants=line_variants,
        payment_method=payment_method,
        adapter_amount=adapter_amount,
        tax_policy=tax_policy,
        tax_lines=tax_lines,
        tax_error=tax_error,
    )
    result = _create_order_atomically(attempt, cart)
    if result is not _STALE_CART:
        return result
    # The cart changed (typically a capture): answer the keyed replay from the
    # validated purchase before the snapshot is lost.
    replay = replay_stale_cart(
        request, user, owner, idempotency_key, cart, cart_items, coupon, body
    )
    if replay is not None:
        return replay
    if _stale_retried:
        return Response(
            {"error": "Cart changed while placing the order; retry"},
            status=status.HTTP_409_CONFLICT,
        )
    # Reprice the cart as it is now. One retry, then the 409.
    return place_order(request, idempotency_key, _stale_retried=True)


@dataclass(frozen=True)
class _Attempt:
    """One validated submission, as read before the transaction."""

    user: Any
    guest_email: str
    owner: dict[str, Any]
    body: Any
    cart_items: Any
    coupon: Coupon | None
    discount_amount: Decimal
    merchandise_total: Decimal
    idempotency_key: str | None
    request: Any
    unit_prices: dict[int, Decimal]
    line_variants: dict[int, Any]
    payment_method: str
    adapter_amount: Any
    tax_policy: Any
    tax_lines: Any
    tax_error: Exception | None


_PLACEMENT_REFUSALS = (
    CodDisabled,
    CodTotalOverCap,
    TotalChanged,
    ShippingUnavailable,
    UnknownRegion,
    NoMatchingTaxRule,
    InvalidTaxInput,
    TaxRateUnavailable,
    TaxUnavailable,
    StockUnavailable,
    CouponUsageUnavailable,
)


def _create_order_atomically(attempt, cart, _race_retried=False):
    """Create the order and its rows, or return the collapse/refusal response.

    A refusal must PROPAGATE out of the atomic block: returning from inside it
    commits what was written, and an order with no shipping cost is a free
    shipment.
    """
    try:
        with transaction.atomic():
            # User row outermost (docs/conventions.md, "Lock order"): captures check the user
            # FK at COMMIT, so taking it first is one wait, not a cycle.
            lock_user(attempt.user)

            # Same-session submissions serialize on the cart row; the loser re-runs dedup.
            snapshot_coupon_id = cart.coupon_id
            current = locked_cart(cart)
            if current is None:
                return _answer_deleted_cart(attempt, cart)
            cart = current

            outcome = _place_on_locked_cart(attempt, cart, snapshot_coupon_id)
            if not isinstance(outcome, Order):
                return outcome
            order = outcome

    except IntegrityError:
        if attempt.idempotency_key is None:
            raise
        winner_response = _answer_lost_key_race(attempt, cart)
        if winner_response is not None:
            return winner_response
        if not _race_retried:
            return _create_order_atomically(attempt, cart, _race_retried=True)
        return _key_conflict()
    except _PLACEMENT_REFUSALS as exc:
        return _refusal_response(exc)

    response = checkout_response(
        order,
        status.HTTP_201_CREATED,
        include_guest_token=attempt.user is None,
    )
    if attempt.user is None:
        # A failed post-commit session write must not replace this response: its token is
        # the only credential for the order.
        response.guest_credential = True
    return response


def _answer_deleted_cart(attempt, cart):
    """A sign-in merge deleted the cart while we waited for its lock."""
    replay = replay_stale_cart(
        attempt.request,
        attempt.user,
        attempt.owner,
        attempt.idempotency_key,
        cart,
        attempt.cart_items,
        attempt.coupon,
        attempt.body,
    )
    if replay is not None:
        return replay
    return Response({"error": "Cart is empty"}, status=status.HTTP_400_BAD_REQUEST)


def _place_on_locked_cart(attempt, cart, snapshot_coupon_id):
    """The new ``Order``, a collapse response, or ``_STALE_CART``."""
    if cart_snapshot_changed(cart, attempt.cart_items, snapshot_coupon_id):
        return _STALE_CART

    _serialize_keyless_guest(attempt)

    existing = _answer_from_existing_order(attempt, cart)
    if existing is not None:
        return existing

    # Again after the probes: a capture may have committed since the first check.
    if cart_snapshot_changed(cart, attempt.cart_items, snapshot_coupon_id):
        return _STALE_CART

    shipping, tax_quote = _lock_and_price(attempt)
    return _write_order(attempt, cart, shipping, tax_quote)


def _serialize_keyless_guest(attempt):
    """Keyless cross-session race (#82 F6a).

    Each session locks only its own cart, so two same-email keyless guests can
    both miss the dedup probe. An advisory lock serializes them; the loser
    re-probes after the winner commits. A hash collision only delays.
    """
    if (
        attempt.user is None
        and attempt.idempotency_key is None
        and connection.vendor == "postgresql"
    ):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                [f"guest-checkout:{attempt.guest_email}"],
            )


def _answer_from_existing_order(attempt, cart):
    duplicate = find_duplicate_pending_order(
        attempt.owner, attempt.cart_items, attempt.coupon, attempt.body
    )
    if duplicate is not None:
        collapsed = collapse_onto_duplicate(
            duplicate,
            attempt.idempotency_key,
            attempt.user,
            attempt.owner,
            attempt.request,
            cart,
        )
        if collapsed is not None:
            return collapsed

    return replay_by_key(
        attempt.user,
        attempt.owner,
        attempt.idempotency_key,
        attempt.cart_items,
        attempt.coupon,
        attempt.body,
        request=attempt.request,
        cart=cart,
    )


def _lock_and_price(attempt):
    """Locks in the order of docs/conventions.md, then prices."""
    # Product rows before shipping rows: a capture holds products and may ask for a
    # shipping row at COMMIT, so pricing first would deadlock.
    lock_product_rows(attempt.cart_items)

    # A COD order takes its lines now (lines follow products in the lock order).
    if attempt.payment_method == PAYMENT_METHOD_COD:
        CartItem.objects.filter(
            pk__in=[line.pk for line in attempt.cart_items]
        ).delete()

    # Coupon before shipping in the lock order; reserve_coupon re-locks the same row
    # after the order insert, when shipping is already held.
    if attempt.coupon is not None:
        Coupon.objects.select_for_update().get(pk=attempt.coupon.pk)

    shipping, tax_quote = price_order(
        attempt.user,
        attempt.body,
        attempt.cart_items,
        attempt.coupon,
        attempt.discount_amount,
        attempt.merchandise_total,
        attempt.line_variants,
        attempt.adapter_amount,
        attempt.payment_method,
        attempt.tax_policy,
        attempt.tax_lines,
        attempt.tax_error,
    )

    # Raised, so the COD line removal rolls back with it.
    shown_total, _rejection = expected_total(attempt.body)
    if shown_total is not None and shown_total != shipping[4]:
        raise TotalChanged(shipping[4])

    return shipping, tax_quote


def _write_order(attempt, cart, shipping, tax_quote):
    """Write the order, its rows, and its stock and coupon holds."""
    user = attempt.user
    order = create_order_row(
        user,
        attempt.guest_email,
        attempt.body,
        attempt.coupon,
        attempt.discount_amount,
        shipping,
        attempt.payment_method,
        tax=tax_quote,
    )

    # Bound in this transaction so a capture, even a session-less webhook, can find and
    # empty the cart.
    cart.order = order
    cart.save(update_fields=["order"])
    claim_cart_lines(
        order,
        attempt.cart_items,
        taken=attempt.payment_method == PAYMENT_METHOD_COD,
    )

    # So a same-browser retry can prove ownership without the token.
    if user is None:
        remember_guest_order(attempt.request, order)

    record_order_status_event(user, order)

    bind_order_key(order, attempt.idempotency_key)

    items_by_key = snapshot_order_items(
        order, attempt.cart_items, attempt.unit_prices, attempt.line_variants
    )

    if tax_quote is not None:
        record_tax_snapshot(
            order=order,
            quote=tax_quote,
            items_by_key=items_by_key,
        )
        assert_order_tax_reconciles(order)

    # The oversell gate: checkouts serialize on product rows and the loser is refused
    # before a payment intent exists.
    order_lines = list(order.items.select_related("product").all())
    lock_available_products(order_lines, exclude_order=order)

    mint_order_reservations(order, order_lines, user)

    # Product locks precede the coupon lock: Cart -> Order -> Product -> Coupon.
    reserve_coupon(attempt.coupon, order)

    record_order_trail(user, order, attempt.cart_items, attempt.coupon, shipping)

    if user is None and attempt.payment_method == PAYMENT_METHOD_COD:
        notifications.enqueue_durable("order.cod_placed", {"order": order})

    return order


def _key_conflict():
    return Response(
        {"error": "idempotency_key_conflict"},
        status=status.HTTP_409_CONFLICT,
    )


def _answer_lost_key_race(attempt, cart):
    """Collapse onto the committed winner of a key-bind race (#82), never a 500.

    Two guest sessions can share (email, key) and both pass the probes. None
    means both binds aborted with no winner yet: the caller retries once, then
    answers 409.
    """
    winner = (
        Order.objects.filter(**attempt.owner, idempotency_key=attempt.idempotency_key)
        .prefetch_related("items")
        .first()
    )
    if winner is None:
        return None
    if guest_replay_refused(attempt.user, attempt.request, winner, cart) or (
        attempt.user is None
        and not same_purchase(winner, attempt.cart_items, attempt.coupon, attempt.body)
    ):
        return _key_conflict()
    logger.info(
        "Checkout idempotency: order %s replayed (Idempotency-Key race)",
        winner.id,
    )
    return checkout_response(winner, status.HTTP_200_OK)


def _refusal_response(exc):
    if isinstance(exc, CodDisabled):
        return Response(
            {
                "error": "Cash on delivery is not available",
                "code": "cod_unavailable",
                "details": {},
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if isinstance(exc, CodTotalOverCap):
        cap = quantize_money(settings.COD_MAX_ORDER_TOTAL)
        return Response(
            {
                "error": (
                    "Cash on delivery is not available for orders above "
                    f"{money_string(cap)}"
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    # Full envelope: the handler would label it "conflict".
    if isinstance(exc, TotalChanged):
        return Response(
            {
                "error": "The order total has changed. Review it and confirm again.",
                "code": "total_changed",
                "details": {
                    "total": money_string(exc.total),
                    "currency": settings.DEFAULT_CURRENCY,
                },
            },
            status=status.HTTP_409_CONFLICT,
        )
    # A 400 with the reason: never a 500, never silent free shipping.
    if isinstance(exc, ShippingUnavailable):
        return Response(
            {"error": exc.public_message}, status=status.HTTP_400_BAD_REQUEST
        )
    if isinstance(exc, UnknownRegion):
        message = "Enter a recognised state or union territory."
        return Response(
            {"error": message, "state": [message]},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if isinstance(exc, StockUnavailable):
        logger.info(
            "Checkout refused: product %s requested %s, available %s",
            exc.product_id,
            exc.requested,
            exc.available,
        )
        return Response(
            {"error": "An item is no longer available in the requested quantity"},
            status=status.HTTP_409_CONFLICT,
        )
    if isinstance(exc, CouponUsageUnavailable):
        return Response(
            {"error": COUPON_LIMIT_MESSAGE}, status=status.HTTP_400_BAD_REQUEST
        )
    # Tax: refuse, never charge zero.
    logger.warning("Checkout refused: tax could not be priced: %s", exc)
    return Response(
        {"error": TAX_REFUSED_MESSAGE},
        status=status.HTTP_400_BAD_REQUEST,
    )
