"""Checkout: the order lifecycle's opening move, plus the guest order read and
the public coupon preview. A signed-in customer checks out as themselves; an
anonymous caller becomes a guest order identified by a canonical ``guest_email``
and a one-time bearer token. Order creation owns both collapse guards (duplicate
window and header-keyed idempotency)."""

import logging
import re
import secrets
from datetime import timedelta
from decimal import Decimal
from functools import wraps

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes, throttle_scope
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from cart.models import CartItem
from cart.services import claim_cart_lines, locked_cart, resolve_cart
from common import notifications
from common.models import AuditEvent
from common.money import quantize_money
from config.openapi import ERROR_ENVELOPE_REF

# Checkout mints the lifecycle's stock holds.
from products.models import ProductVariant, StockReservation

# The client names a delivery OPTION only, never an amount, so the shipping
# cost stays out of the client's hands.
from shipping.parcel import resolved_lines_weight_grams
from shipping.pricing import (
    ShippingUnavailable,
    adapter_shipping_amount,
    quote_shipping,
)
from tax.policy import InvalidTaxInput, NoMatchingTaxRule, TaxRateUnavailable

from .._deadlock import map_deadlock_exhaustion
from ..access import (
    GUEST_TOKEN_HEADER as GUEST_TOKEN_HEADER,
)
from ..access import (
    GUEST_TOKEN_MAX_LENGTH,
    guest_email_fingerprint,
    guest_token,
    is_lookup_safe,
    order_not_found,
    owns_order,
    resolve_owned_order,
)
from ..inventory import (
    StockUnavailable,
    coupon_committed_uses,
    lock_available_products,
    lock_product_rows,
    valid_coupon_hold_count,
    with_deadlock_retries,
)
from ..locking import lock_user
from ..maintenance import maintenance_active
from ..models import Coupon, Order, OrderItem, OrderStatusEvent
from ..serializers import CouponPreviewSerializer, OrderSerializer, money_string

# Order-creation transition audit trigger.
from ..state import (
    PAYMENT_METHOD_COD,
    PAYMENT_METHOD_PREPAID,
    TRIGGER_ORDER_CREATE,
)
from ..tax import (
    TaxUnavailable,
    UnknownRegion,
    assert_order_tax_reconciles,
    quote_order_tax,
    record_tax_snapshot,
    regime_for,
    resolve_policy,
    taxable_lines,
)
from ..tax import enabled as tax_enabled

logger = logging.getLogger(__name__)

# task: PR215-delta1 -- sentinel: no carrier amount pre-resolved by the caller.
_ADAPTER_NOT_RESOLVED = object()
# The pre-lock cart snapshot no longer matches the locked cart: re-resolve
# instead of placing an order from lines another request already cleared.
_STALE_CART = object()


def _maintenance_active():
    """The view-layer name for the shared availability policy.

    Kept as a local seam so tests can pin the gate without the ops model; the
    policy itself lives in ``orders.maintenance`` for the webhook and the
    future event layer.
    """
    return maintenance_active()


def _maintenance_refusal():
    """The one refusal every write door answers while maintenance is on.

    Constant and input-independent: a caller cannot distinguish an existing
    order from a missing one, or a valid submission from an invalid one,
    through the maintenance response.
    """
    if not _maintenance_active():
        return None
    return Response(
        {"error": "The store is temporarily unavailable for maintenance."},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


def _maintenance_gated(view):
    """Refuse every write while the store is in maintenance.

    Wraps the view so the gate runs inside DRF's dispatch, before the view
    reads a body, queries an order or calls the gateway. The refusal is
    caller-independent for the callers the view admits: anonymous and
    authenticated submissions get the same 503, so maintenance is one uniform
    store state rather than a per-caller policy. Account-only views keep their
    own auth checks.
    """

    @wraps(view)
    def guarded(request, *args, **kwargs):
        refusal = _maintenance_refusal()
        if refusal is not None:
            return refusal
        return view(request, *args, **kwargs)

    return guarded


class _CouponUsageUnavailable(Exception):
    """No coupon usage slot remains for the order being created."""

    def __init__(self):
        super().__init__("This coupon has reached its usage limit")


class _CodDisabled(Exception):
    """A new COD order while the store has COD switched off."""


class _CodTotalOverCap(Exception):
    """A COD checkout priced above the store's COD cap (settings)."""


class _TotalChanged(Exception):
    """The priced total is not the one the shopper was shown."""

    def __init__(self, total):
        super().__init__(total)
        self.total = total


# No sign, exponent or special value: nothing Decimal() reads beyond plain money.
EXPECTED_TOTAL_PATTERN = re.compile(r"[0-9]{1,8}(\.[0-9]{1,2})?")


def _expected_total(body):
    """``(total, rejection)`` for the body's optional expected_total."""
    if "expected_total" not in body:
        return None, None
    raw = body.get("expected_total")
    if not isinstance(raw, str) or not EXPECTED_TOTAL_PATTERN.fullmatch(raw):
        return None, Response(
            {"error": "expected_total must be a decimal amount string"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return Decimal(raw), None


# The payment method the client names at checkout; absent means prepaid,
# exactly the model default the row carried before COD input existed.
def _requested_payment_method(body):
    """``(method, rejection)`` for the body's payment_method, or a 400.

    Absent (or a blank string) still means prepaid, the pre-COD default. An
    explicit JSON ``null`` is NOT absent: it names no allowed choice, so it is
    refused like any other non-string value instead of silently pricing
    prepaid.
    """
    if "payment_method" not in body:
        return PAYMENT_METHOD_PREPAID, None
    raw = body.get("payment_method")
    if isinstance(raw, str) and not raw.strip():
        return PAYMENT_METHOD_PREPAID, None
    normalized = raw.strip().lower() if isinstance(raw, str) else None
    if normalized not in (PAYMENT_METHOD_PREPAID, PAYMENT_METHOD_COD):
        return None, Response(
            {"error": "payment_method must be 'prepaid' or 'cod'"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return normalized, None


# Cap mirrors the Order.idempotency_key column width, so an oversized value is a
# 400 here instead of a database error at insert time.
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
IDEMPOTENCY_KEY_MAX_LENGTH = 128
# The key is an opaque client token: stored in a text column and compared by
# the replay query, so it must be a stable, printable identity. Whitespace
# (including the newline), commas, controls (Postgres refuses NUL outright)
# and non-ASCII confusables (zero-width, emoji) are refused; letters, digits
# and the punctuation real clients mint (UUIDs, slugs, dotted versions) stay.
IDEMPOTENCY_KEY_PATTERN = re.compile(r"[A-Za-z0-9._:-]+")

# The checkout address formats, shared with the storefront's client-side
# rules (frontend AddressForm): a phone is 10-15 digits, optionally separated
# by spaces or hyphens, and an Indian pincode is six digits whose first digit
# is 1-9 (so "000000" is not a pincode).
PHONE_PATTERN = re.compile(r"[0-9]{10,15}")
PINCODE_PATTERN = re.compile(r"[1-9][0-9]{5}")

# Guest orders placed by this browser session. Checkout stores the ids beside
# the session cart so a retry from the same browser can prove it placed the
# order without replaying the guest token; a fresh session cannot.
GUEST_ORDER_SESSION_KEY = "guest_order_ids"
# Beside the ids: the canonical guest email each placed order was minted
# under, so a converted order (whose email column is cleared) can still be
# matched to the guest namespace its keyed replay arrives in.
GUEST_ORDER_EMAILS_SESSION_KEY = "guest_order_emails"
GUEST_ORDER_SESSION_LIMIT = 20


def _object_body(data):
    """The write body as a dict, or ``{}`` when it is not a JSON object. A
    non-object body has no ``.get``, so reading one would 500 a public write
    endpoint; inlined from ``cart.views`` to avoid an import cycle."""
    return data if isinstance(data, dict) else {}


# The guest read credential lives in ``orders.access`` beside the ownership
# rule; the header name and width are re-exported from this module because the
# rest of the suite imports them here.


def _guest_checkout_refused():
    """Retained for the ``orders.views`` package re-export.

    The anonymous door now asks for a guest email instead of refusing every
    submission, so nothing on the checkout path calls this.
    """
    return Response(
        {
            "error": (
                "Guest checkout is not available. "
                "Sign in or create an account to place an order."
            )
        },
        status=status.HTTP_403_FORBIDDEN,
    )


def _field_length_rejection(field, value):
    """A 400 when ``value`` is wider than the column it is written to. SQLite
    ignores ``varchar(n)`` while Postgres raises ``DataError``, so the limit is
    read off the model field to keep refusal and column in step."""
    max_length = Order._meta.get_field(field).max_length
    if max_length is None:
        return None
    if len(str(value)) <= max_length:
        return None
    return Response(
        {"error": f"{field} must be at most {max_length} characters"},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _guest_lookup_miss():
    """The one answer every guest lookup failure gets: identical for a bad
    token, an unknown number and somebody else's order, so the endpoint is not
    an order-existence oracle."""
    return order_not_found()


def _checkout_response(order, status_code, include_guest_token=False):
    """The checkout body. The guest credential is disclosed only when the
    caller opts in, and the only such caller is the minting 201: SC-3.6
    forbids disclosure on a keyed replay, which recovers a lost 201 through
    the emailed claim code instead. Every collapse/replay answer omits it."""
    context = {"include_guest_token": True} if include_guest_token else {}
    return Response(OrderSerializer(order, context=context).data, status=status_code)


# Must stay in step with create_order's required_fields (same payload).
_SHIPPING_FIELDS = ("full_name", "phone", "address", "city", "state", "pincode")


def _sole_active_variant_id(product_id, cache):
    """The product's one active variant id, or None; cached per dedup probe."""
    if product_id not in cache:
        ids = list(
            ProductVariant.objects.filter(
                product_id=product_id, is_active=True
            ).values_list("id", flat=True)
        )
        cache[product_id] = ids[0] if len(ids) == 1 else None
    return cache[product_id]


def _order_lines(cart_items):
    """Order identity as sorted (product_id, variant_id, quantity) triples,
    independent of cart iteration order. A legacy (variant-less) line
    resolves to the product's sole active variant — the same resolution
    the snapshot applies — so a replayed legacy cart still matches the
    order it placed."""
    cache: dict[int, int | None] = {}
    triples = []
    for item in cart_items:
        variant_id = item.variant_id
        if variant_id is None:
            variant_id = _sole_active_variant_id(item.product_id, cache)
        triples.append((item.product_id, variant_id, item.quantity))
    return sorted(triples, key=lambda triple: (triple[0], triple[1] or 0, triple[2]))


def _same_purchase(order, cart_items, coupon, payload):
    """Does ``order`` describe the purchase this submission is making? Four
    agreements beyond owner identity: cart lines, coupon, full shipping payload
    and delivery option."""
    if _order_lines(order.items.all()) != _order_lines(cart_items):
        return False
    if order.coupon_id != (coupon.pk if coupon else None):
        # a deliberate coupon difference is a new purchase, not a retry
        return False
    return _same_delivery(order, payload)


def _same_delivery(order, payload):
    """Does the payload agree with ``order`` on payment and delivery?"""
    requested_method, rejection = _requested_payment_method(payload)
    if rejection is not None or requested_method != order.payment_method:
        # a deliberate payment-method difference is a new purchase too
        return False
    if not _same_shipping_choice(order, payload):
        return False
    shipping = tuple(payload.get(field) for field in _SHIPPING_FIELDS)
    return tuple(getattr(order, field) for field in _SHIPPING_FIELDS) == shipping


# The client-supplied delivery OPTION is a method code, never an amount.
SHIPPING_METHOD_FIELD = "shipping_method"

# Fixed public text: the rate detail is logged, never returned.
TAX_REFUSED_MESSAGE = (
    "Tax could not be priced for this order. Please check the delivery "
    "address and try again."
)


def _requested_shipping_code(payload):
    """The normalized delivery option this submission names, or None. An absent
    or blank value means the server priced the destination itself."""
    raw = payload.get(SHIPPING_METHOD_FIELD)
    if raw is None:
        return None
    return str(raw).strip() or None


def _same_shipping_choice(order, payload):
    """Does the delivery option this submission names agree with the order's? A
    keyless replay that named no option agrees with whatever the server chose."""
    requested = _requested_shipping_code(payload)
    if requested is None:
        return True
    priced_as = order.shipping_method.code if order.shipping_method_id else None
    return priced_as == requested


def _converted_guest_fingerprints(order_ids):
    """``{order_id: keyed guest-email fingerprint}`` for converted orders.

    Conversion (orders.views.guest_claim) is the only writer of the
    ``order.guest_converted`` audit event, and its detail carries the
    fingerprint — provenance that survives the guest columns being cleared.
    The digest is keyed and order-scoped (orders.access), so it is neither
    confirmable nor linkable from the audit log alone.
    """
    events = AuditEvent.objects.filter(
        event_type="order.guest_converted", order_id__in=list(order_ids)
    ).values_list("order_id", "detail")
    return {
        order_id: (detail or {}).get("guest_email_fingerprint")
        for order_id, detail in events
    }


def _find_duplicate_pending_order(owner, cart_items, coupon, payload):
    """Return the owner's recent pending order with the identical payload, or
    None to create. Checkout doesn't clear the cart, so a double-click would
    otherwise mint a second payable order (and a second charge target)."""
    cutoff = timezone.now() - timedelta(seconds=settings.CHECKOUT_DEDUP_WINDOW_SECONDS)
    candidates = (
        Order.objects.filter(
            **owner,
            status="pending",
            created_at__gte=cutoff,
        )
        # Payable gate mirrors verify_payment.
        .filter(Q(razorpay_payment_id__isnull=True) | Q(razorpay_payment_id=""))
        .prefetch_related("items")
        .order_by("-created_at")
    )
    candidates = list(candidates)
    if isinstance(owner, dict) and owner.get("user") is not None:
        # An account probe must not adopt a converted guest order: conversion
        # cleared its key, so adoption would bind the fresh account key to
        # the import and every later keyed retry would return it instead of
        # the purchase made under the account. Genuinely keyless account
        # orders (no conversion event) still adopt as before.
        converted_ids = _converted_guest_fingerprints(
            [candidate.pk for candidate in candidates]
        )
        candidates = [c for c in candidates if c.pk not in converted_ids]
    for candidate in candidates:
        if _same_purchase(candidate, cart_items, coupon, payload):
            return candidate
    return None


def _replay_placed_cod(request, user, owner, idempotency_key, cart, body):
    """The keyed retry of a COD placement, which left the cart empty."""
    if idempotency_key is None:
        return None
    with transaction.atomic():
        lock_user(user)
        order = (
            Order.objects.filter(
                **owner,
                idempotency_key=idempotency_key,
                payment_method=PAYMENT_METHOD_COD,
            )
            .prefetch_related("items")
            .first()
        )
        if order is None or _guest_replay_refused(user, request, order, cart):
            return None
        # As in ``_replay_by_key``: a guest key names one submission. The lines
        # have left the cart, so only what the body repeats can be compared.
        if user is None:
            if cart is None:
                code = body.get("coupon_code")
            else:
                code = _checkout_coupon_code(body, cart)
            used = order.coupon.code if order.coupon_id else ""
            # No coupon named is a change only on the cart that placed the order.
            comparable = code or (cart is not None and cart.order_id == order.pk)
            if not _same_delivery(order, body) or (
                comparable and str(code or "").lower() != used.lower()
            ):
                return Response(
                    {"error": "idempotency_key_conflict"},
                    status=status.HTTP_409_CONFLICT,
                )
        return _checkout_response(order, status.HTTP_200_OK)


# A checkout still losing the number race after this many attempts fails loudly
# (the whole transaction rolls back) instead of looping forever.
ORDER_NUMBER_ATTEMPTS = 5


def _current_year():
    """The order-number year bucket, the only clock the format depends on."""
    return timezone.now().year


def _generate_order_number():
    """Mint a customer-facing order number: a year bucket plus a random suffix
    from ``secrets`` (never ``random``). The unique constraint on
    ``Order.order_number`` remains the concurrency authority."""
    year = _current_year()
    return f"ORD-{year}-{secrets.token_hex(4).upper()}"


def _mint_order_reservations(order, lines, user):
    """Mint one hold per order line inside the caller's atomic block, so a
    rollback leaves no hold. The caller has already locked the products and
    enforced available-to-sell, so the mint itself is the serialization
    point's write, not another check."""
    expires_at = (
        StockReservation.ORDER_LIFETIME_EXPIRY
        if order.payment_method == PAYMENT_METHOD_COD
        else StockReservation.expiry_from_now()
    )
    for line in lines:
        if line.variant_id is not None:
            # A stale NULL-variant survivor is this line's hold under its
            # pre-variant key: re-target it, never mint a second hold.
            stale = (
                StockReservation.objects.select_for_update()
                .filter(order=order, product=line.product, variant__isnull=True)
                .first()
            )
            if stale is not None:
                stale.variant = line.variant
                stale.quantity = line.quantity
                stale.expires_at = expires_at
                stale.status = StockReservation.Status.ACTIVE
                stale.save(
                    update_fields=["variant", "quantity", "expires_at", "status"]
                )
                continue
        try:
            # Savepoint: a lost (order, product, variant) mint race rolls back only this
            # insert, leaving the outer transaction usable for the re-target.
            # Post-flip the hold is variant-keyed: it reserves the bought
            # variant's units, not the product's aggregate.
            with transaction.atomic():
                StockReservation.objects.create(
                    product=line.product,
                    variant=line.variant,
                    order=order,
                    owner=user,
                    quantity=line.quantity,
                    expires_at=expires_at,
                )
        except IntegrityError:
            # The (order, product, variant) unique constraint is the
            # authority: a replay re-targets its own line's survivor only.
            reservation = StockReservation.objects.select_for_update().get(
                order=order, product=line.product, variant=line.variant
            )
            reservation.variant = line.variant
            reservation.quantity = line.quantity
            reservation.expires_at = expires_at
            reservation.status = StockReservation.Status.ACTIVE
            reservation.save(
                update_fields=["variant", "quantity", "expires_at", "status"]
            )


def _resolve_checkout_cart(request):
    """The caller's cart and lines, or the refusal response that ends the view.

    D-04a/D-07: the SAME ownership rule the cart endpoints use. A customer
    who signed in checks out their ACCOUNT cart; a legacy guest order read
    stays scoped to the caller's session cart. create=False keeps the
    documented "Cart not found" 404 instead of minting an empty cart.
    """
    cart = resolve_cart(request, create=False)

    if cart is None:
        return (
            None,
            None,
            Response({"error": "Cart not found"}, status=status.HTTP_404_NOT_FOUND),
        )

    cart_items = cart.items.select_related("product", "variant").all()

    if not cart_items.exists():
        return (
            cart,
            cart_items,
            Response({"error": "Cart is empty"}, status=status.HTTP_400_BAD_REQUEST),
        )

    return cart, cart_items, None


def _cart_snapshot_changed(cart, cart_items, coupon_id):
    """Whether the locked cart no longer holds what was read before it.

    ``cart_items`` is the evaluated pre-lock snapshot and ``coupon_id`` its
    coupon; a capture may have cleared or repriced the lines while this
    request waited, and the coupon endpoints apply/remove a coupon under the
    same cart-row lock. Item lines are the priced merchandise and the coupon
    is the priced discount, so both are part of the snapshot. Compared as
    sorted tuples because neither queryset carries an explicit order.
    """
    if cart.coupon_id != coupon_id:
        return True
    locked_lines = sorted(
        cart.items.values_list("id", "product_id", "variant_id", "quantity")
    )
    snapshot_lines = sorted(
        (item.id, item.product_id, item.variant_id, item.quantity)
        for item in cart_items
    )
    return locked_lines != snapshot_lines


def _validate_checkout_payload(body):
    """The shipping payload's required fields, shapes and column widths, or a 400.

    Every check runs at the boundary, before the atomic block (and therefore
    before any order row, stock hold, coupon reservation or provider call).
    A non-string JSON value is the trap this closes: ``["560001"]`` survives a
    truthiness test and reaches ``.strip()`` in shipping pricing (AttributeError
    -> 500), a list ``full_name`` is stringified into the INSERT, and a NUL byte
    is the one character PostgreSQL text cannot store (psycopg DataError ->
    500). The loops stay separate on purpose: every missing field is answered
    before any shape or width is checked, which is the order this endpoint has
    always answered in.
    """
    required_fields = [
        "full_name",
        "phone",
        "address",
        "city",
        "state",
        "pincode",
    ]

    for field in required_fields:
        if not body.get(field):
            return Response(
                {"error": f"{field} is required"}, status=status.HTTP_400_BAD_REQUEST
            )

    for field in _SHIPPING_FIELDS:
        value = body[field]
        if not isinstance(value, str):
            return Response(
                {"error": f"{field} must be a string"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if "\x00" in value:
            return Response(
                {"error": f"{field} must not contain NUL bytes"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not value.strip():
            return Response(
                {"error": f"{field} is required"}, status=status.HTTP_400_BAD_REQUEST
            )

    # [R-1.13] The same varchar-width trap the guest email had, on the rest
    # of the shipping payload: SQLite does not enforce `full_name`'s 150 or
    # `phone`'s 15, so an over-length value is a 201 in the suite and a
    # DataError on the production Postgres. Refused here, before the atomic
    # block opens and therefore before any row exists.
    for field in _SHIPPING_FIELDS:
        length_rejection = _field_length_rejection(field, body[field])

        if length_rejection is not None:
            return length_rejection

    phone_digits = body["phone"].strip().replace(" ", "").replace("-", "")
    if not PHONE_PATTERN.fullmatch(phone_digits):
        return Response(
            {"error": "phone must be 10 to 15 digits"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not PINCODE_PATTERN.fullmatch(body["pincode"]):
        return Response(
            {"error": "pincode must be a 6-digit pincode"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    coupon_code = body.get("coupon_code")
    if coupon_code is not None and not _is_coupon_code(coupon_code):
        return Response(
            {"error": "coupon_code must be a string without NUL bytes"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return None


def _is_coupon_code(value):
    """Text the coupon lookup can bind: no NUL, no lone surrogate."""
    if not isinstance(value, str) or "\x00" in value:
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _canonical_guest_email(body):
    """The guest's canonical identity, or the 400 that refuses the submission.

    task: T-20261120-006
    The same whitespace/case shape must dedupe across sessions, so the identity
    is ``strip().lower()`` before validation. The 254-char column is refused
    here, otherwise SQLite accepts a value Postgres rejects at insert time.
    """
    raw = body.get("guest_email")
    email = str(raw).strip().lower() if raw is not None else ""

    if not email:
        return None, Response(
            {"error": "guest_email is required"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    length_rejection = _field_length_rejection("guest_email", email)
    if length_rejection is not None:
        return None, length_rejection

    try:
        validate_email(email)
    except ValidationError:
        return None, Response(
            {"error": "Enter a valid email address."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return email, None


def _public_unit_price(product, variant=None):
    """The price charged for one cart line.

    task: T-20261206-002; #108/#130 slice E
    A line naming a variant is charged that variant's own price — what
    the catalogue shows for the bought variant — never the legacy
    ``Product.price`` column and never another variant's minimum. A
    legacy line reads the same active-variant minimum as
    ``ProductSerializer.get_price``. A product with no variant row at all
    is the pre-variant legacy shape and keeps its column price; a variant
    (or product) whose rows expose no price has no public price and is
    not sellable.
    """
    if variant is not None:
        return variant.price
    variants = list(product.variants.all())
    prices = [
        variant.price
        for variant in variants
        if variant.is_active and variant.price is not None
    ]
    if prices:
        return min(prices)
    if not variants:
        return product.price
    return None


def _resolve_line_variant(cart_item):
    """The variant a cart line buys, or None for the legacy column path.

    A named variant is authoritative as-is. A legacy line resolves only
    when the product has exactly one active variant (the #121 backfill
    shape); zero variant rows keep the legacy column, and multiple
    active variants leave the line ambiguous (the scan refuses it).
    Returns ``(variant, ambiguous)``.
    """
    if cart_item.variant_id is not None:
        return cart_item.variant, False
    rows = list(cart_item.product.variants.all())
    if not rows:
        return None, False
    active = [row for row in rows if row.is_active]
    if len(active) == 1:
        return active[0], False
    if not active:
        return None, False
    return None, True


def _cart_line_variant_unavailable(cart_item):
    """True when the line names a retired or foreign variant.

    task: T-20261206-002
    A cart row may outlive the variant it was added for. The parent product can
    still be on sale through another variant, so the line itself must be
    refused; a legacy line with no variant keeps the product-level answer.
    """
    variant = cart_item.variant
    if variant is None:
        return False
    return variant.product_id != cart_item.product_id or not variant.is_active


def _scan_cart_lines(cart_items):
    """Collect delisted products, short lines and the merchandise subtotal.

    SPEC-6-01 [6.2.22]: a cart line that outlasted its stock (stock can
    drop after the item was added) must not become an order the customer
    can pay for. This gate is advisory and read-only, and deliberately
    reads raw on-hand only: the canonical ATS figure (net of holds and
    safety stock) is decided under product row locks inside the creation
    block, with the capture writer as the late-capture backstop. An
    advisory 400 here still catches a line whose quantity exceeds physical
    stock without making an unlocked holds read a second authority.

    MERCHANT-DELIST: a line whose product was taken off sale after it was
    added is not buyable at ANY quantity, so it is collected for its own
    refusal rather than the stock gate -- fixing the quantity can never fix
    it. The whole checkout is refused (never a silent skip of the line,
    which would charge the customer for a cart they did not submit), and the
    line itself is deliberately left in the cart: removal is the customer's
    call -- they see the line and the refusal names it -- and a relist makes
    the line buyable again without the customer having to rebuild the cart.

    task: T-20261206-002
    A retired variant gets the same uniform refusal as a delisted product.
    The subtotal uses the public variant-derived price, so the order total,
    coupon math, and the OrderItem snapshots cannot disagree with the
    catalogue/cart price.

    task: T-20261210-006
    The resolved unit price per cart line is returned beside the subtotal
    so the order writer snapshots the price this scan charged at, never a
    second read that a mid-checkout catalogue edit could move.

    #108/#130 slice E: the resolved variant per line is returned beside
    the price for the same reason (snapshot/mint never re-resolve), plus
    a cart-shape verdict: ``mixed`` when variant-named and legacy lines
    share a *product* in the cart (#187-F7), ``ambiguous`` when a legacy
    line cannot resolve to a sole active variant.
    """
    unavailable = []

    delisted = []

    subtotal_amount = Decimal("0.00")
    unit_prices = {}
    line_variants = {}
    named_variant_products: set[int] = set()
    legacy_products: set[int] = set()
    has_ambiguous_line = False

    for cart_item in cart_items:
        product = cart_item.product

        if cart_item.variant_id is not None:
            named_variant_products.add(cart_item.product_id)
        else:
            legacy_products.add(cart_item.product_id)

        resolved_variant, ambiguous = _resolve_line_variant(cart_item)
        has_ambiguous_line = has_ambiguous_line or ambiguous
        line_variants[cart_item.id] = resolved_variant

        if not product.is_active:
            delisted.append(product)
            continue

        if _cart_line_variant_unavailable(cart_item):
            delisted.append(product)
            continue

        # The resolved variant supplies BOTH price and order identity:
        # a second catalogue read here could charge a sibling's price
        # for the reserved variant if the catalogue moved mid-scan.
        # A legacy line with no resolution charges the product's
        # displayed (active-variant-minimum) price.
        price = _public_unit_price(product, resolved_variant)
        if price is None:
            delisted.append(product)
            continue

        # Advisory on-hand for the bought variant (post-flip authority);
        # the legacy column only for a variant-less product.
        if resolved_variant is not None:
            on_hand = resolved_variant.stock
        elif ambiguous:
            on_hand = product.sellable_stock()
        else:
            on_hand = product.stock
        if cart_item.quantity > on_hand:
            unavailable.append(
                {
                    "name": product.name,
                    "requested": cart_item.quantity,
                    "available": on_hand,
                }
            )

        subtotal_amount += price * cart_item.quantity
        unit_prices[cart_item.id] = price

    # Cart shape (#108/#130 slice E, #187-F7): a *product* is either
    # variant-selected throughout or legacy throughout — never both for
    # the same product, whose lines would resolve onto one stock
    # authority and one hold key. Different products may mix freely:
    # each line already resolved its own price and variant above, and
    # lock_available_products enforces ATS per (product, variant), so a
    # zero-variant product's legacy line beside another product's
    # variant line is priceable and reservable line-by-line. A legacy
    # line on a multi-variant product still cannot resolve at all. Both
    # refusals are deterministic and precede any money math answer.
    shape_rejection = None
    if named_variant_products & legacy_products:
        shape_rejection = "mixed"
    elif has_ambiguous_line:
        shape_rejection = "ambiguous"

    return (
        delisted,
        unavailable,
        subtotal_amount,
        unit_prices,
        line_variants,
        shape_rejection,
    )


def _cart_line_rejection(delisted, unavailable, shape_rejection=None):
    """The 400 for a bad cart shape, delisted products or short lines.

    The shape refusal (#108/#130 slice E, #187-F7) takes precedence over
    both: a same-product mixed cart, or a legacy line that cannot
    resolve, cannot be priced line-by-line at all, so neither the
    delist nor the stock advice is well-defined. The delist
    refusal takes precedence over the stock one: a line that is
    not for sale is unfixable by quantity, so telling the customer to
    "reduce the quantity" first would be wrong advice.
    """
    if shape_rejection == "mixed":
        return Response(
            {
                "error": "Cart contains both variant-selected and legacy "
                "items; remove the legacy items to continue."
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if shape_rejection == "ambiguous":
        return Response(
            {
                "error": "An item in the cart does not name a variant; "
                "remove and re-add it to continue."
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if delisted:
        # Sorted by pk: the cart queryset carries no ORDER BY, and a
        # deterministic body (same names, same order, every retry) is what
        # lets a client reliably match refusal entries to cart lines.
        delisted.sort(key=lambda product: product.id)
        names = ", ".join(f'"{product.name}"' for product in delisted)
        if len(delisted) == 1:
            action = "Remove the item from the cart to continue."
        else:
            action = "Remove these items from the cart to continue."
        return Response(
            {
                "error": f"No longer available for purchase: {names}. {action}",
                "products": [
                    {"id": product.id, "name": product.name} for product in delisted
                ],
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if unavailable:
        details = ", ".join(
            f'"{item["name"]}" (requested {item["requested"]}, '
            f"only {item['available']} in stock)"
            for item in unavailable
        )

        if len(unavailable) == 1:
            action = "Reduce the quantity or remove the item to continue."
        else:
            action = "Reduce the quantity or remove these items to continue."

        return Response(
            {
                "error": f"Not enough stock for {details}. {action}",
                "products": unavailable,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    return None


def _checkout_coupon_code(body, cart):
    """The code this submission names, else the one persisted on the cart.

    [R-9.3.5/R-9.3.6] The coupon applied to the cart persists as cart
    state: when the checkout payload posts no explicit code, the
    persisted one becomes the coupon source. The pre-existing validation
    below still re-runs every rule at checkout time (state may have
    changed since apply), so an invalidated coupon is rejected here
    rather than silently riding the FK into the order; a deleted coupon
    is already gone (SET_NULL) and simply applies nothing.
    """
    coupon_code = body.get("coupon_code")

    if not coupon_code and cart.coupon_id:
        coupon_code = cart.coupon.code

    return coupon_code


def _load_checkout_coupon(coupon_code, subtotal_amount):
    """Resolve and validate a named coupon: coupon, discount, or a 400.

    Returns ``(coupon, discount_amount, rejection)``. A coupon that fails a
    rule stops the checkout here, before the atomic creation block; the
    caller answers with ``rejection`` unchanged.
    """
    try:
        coupon = Coupon.objects.get(code__iexact=coupon_code)

    except Coupon.DoesNotExist:
        return (
            None,
            Decimal("0.00"),
            Response(
                {"error": "Invalid coupon code"}, status=status.HTTP_400_BAD_REQUEST
            ),
        )

    if not coupon.active:
        return (
            None,
            Decimal("0.00"),
            Response(
                {"error": "This coupon is inactive"},
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    now = timezone.now()

    if now < coupon.valid_from:
        return (
            None,
            Decimal("0.00"),
            Response(
                {"error": "This coupon is not active yet"},
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    if now > coupon.valid_until:
        return (
            None,
            Decimal("0.00"),
            Response(
                {"error": "This coupon has expired"},
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    if coupon.usage_limit is not None and coupon.used_count >= coupon.usage_limit:
        return (
            None,
            Decimal("0.00"),
            Response(
                {"error": "This coupon has reached its usage limit"},
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    if subtotal_amount < coupon.minimum_order_amount:
        return (
            None,
            Decimal("0.00"),
            Response(
                {
                    "error": "Minimum order amount is required",
                    # The envelope moves this key into details and re-serializes
                    # with DRF's encoder, which would turn a bare Decimal into
                    # the float 5000.0; the wire contract for money is the same
                    # 2-dp string here as everywhere else in the payload.
                    "minimum_order_amount": money_string(coupon.minimum_order_amount),
                },
                status=status.HTTP_400_BAD_REQUEST,
            ),
        )

    # The coupon-type math lives in one helper so this order row and the
    # public preview can never disagree about what a coupon is worth
    # (F-11). A free-shipping coupon returns 0.00 merchandise discount
    # here; its waiver is applied to the delivery quote below instead.
    discount_amount = coupon_merchandise_discount(coupon, subtotal_amount)

    return coupon, discount_amount, None


def _resolve_checkout_coupon(body, cart, subtotal_amount):
    """The coupon and merchandise discount for this submission, or a 400."""
    coupon_code = _checkout_coupon_code(body, cart)

    if not coupon_code:
        return None, Decimal("0.00"), None

    return _load_checkout_coupon(coupon_code, subtotal_amount)


def _reserve_coupon(coupon, order):
    """Hold one usage slot for ``order`` before it can reach capture.

    # task: T-20261118-002
    ``_load_checkout_coupon`` reads ``used_count`` without a lock, so two
    submissions can both see the last slot free. The Coupon row is the
    serialization point: lock it after the order row this transaction just
    inserted (the writers' Order -> Coupon order) and count the orders that
    still hold the coupon. Those rows ARE the reservations, so a rollback
    releases the slot without restoring a counter, and ``used_count`` stays
    the capture-time record of redemptions that the audit path reads.

    A prepaid hold is bounded by the stock-reservation window and counts
    only orders that can still capture: a captured order is already in
    ``used_count``, and an abandoned pending one stops holding once its
    window lapses. A COD ``cod_pending`` hold is durable instead (wt38,
    #236): it holds until collection, cancellation, or refusal, because
    its cash lands after the window lapses.
    """
    if coupon is None:
        return

    Order.objects.select_for_update().get(pk=order.pk)
    locked_coupon = Coupon.objects.select_for_update().get(pk=coupon.pk)

    if locked_coupon.usage_limit is None:
        return

    # A prepaid hold has the same bounded life as the stock reservation
    # minted beside it: an abandoned pending order stops consuming a slot
    # once the window lapses, with no admin action. A COD hold instead
    # rides the order lifecycle (``valid_coupon_hold_count``): it releases
    # only on cancellation (a cancelled COD row retains ``cod_pending``,
    # so the cancelled exclusion is load-bearing) or RTO refusal, and is
    # committed at collection. Captured/collected orders are not holds --
    # used_count is their record. The capture-time gate in
    # commit_order_sale gives live holds priority over a lapsed prepaid
    # one, so an aged prepaid order that later pays cannot take a slot a
    # later checkout was admitted for.
    held_by_other_orders = valid_coupon_hold_count(locked_coupon, exclude_order=order)
    if (
        coupon_committed_uses(locked_coupon) + held_by_other_orders
        >= locked_coupon.usage_limit
    ):
        raise _CouponUsageUnavailable


def _remember_guest_order(request, order):
    """Record that this browser session placed ``order``.

    task: T-20261206-002
    The guest token is the portable credential; this session-scoped list is
    the equivalent proof for a same-browser retry that does not re-send it.
    """
    placed = list(request.session.get(GUEST_ORDER_SESSION_KEY, []))
    if order.id not in placed:
        placed.append(order.id)
    emails = dict(request.session.get(GUEST_ORDER_EMAILS_SESSION_KEY, {}))
    emails[str(order.id)] = order.guest_email
    placed = placed[-GUEST_ORDER_SESSION_LIMIT:]
    request.session[GUEST_ORDER_SESSION_KEY] = placed
    request.session[GUEST_ORDER_EMAILS_SESSION_KEY] = {
        str(pk): emails[str(pk)] for pk in placed if str(pk) in emails
    }


def _guest_replay_proof(user, request, order, cart):
    """Whether a guest replay may disclose ``order``.

    task: T-20261206-002
    The email in the body is not a credential: it only selects which guest
    rows are candidates. Disclosure needs the order's token, or proof that
    this browser session placed the order (the ids recorded at checkout, or
    the cart binding for orders placed before the session list existed).
    Account replays are authenticated by the user row.
    """
    if user is not None:
        return True
    if request is None:
        # Compatibility for direct helper callers; production always passes
        # the request whose ownership rule is being enforced.
        return True
    if owns_order(request, order):
        return True
    if cart is not None and cart.order_id == order.id:
        return True
    placed = request.session.get(GUEST_ORDER_SESSION_KEY, [])
    return order.id in placed


def _guest_replay_refused(user, request, order, cart):
    """Whether a guest replay must be refused without disclosure.

    task: T-20261206-002
    One predicate so the dedup, adoption and keyed-replay guards cannot drift
    apart on who may see an existing guest order.
    """
    return user is None and not _guest_replay_proof(user, request, order, cart)


def _replay_stale_cart(
    request, user, owner, idempotency_key, cart, cart_items, coupon, body
):
    """Answer a keyed replay after a capture changed the cart under us.

    The snapshot passed here is the purchase this submission validated;
    re-reading the cart would lose the comparison that proves the replay is
    that same purchase. The user row is locked first and the cart row second,
    both as the canonical order says, and the LOCKED cart instance (not the
    pre-lock one) is what the guest proof reads - its order binding may have
    been written after preflight. Nothing is disclosed on guest email and key
    alone: ``_replay_by_key`` still requires ``_guest_replay_proof`` and the
    whole-purchase match.

    A sign-in merge may delete the session cart between the stale detection
    and this transaction. That is not an error: the replay runs with the cart
    absent (its token/session proofs still apply), and with no replay the
    answer is the ordinary empty-cart refusal, never a 500.
    """
    if idempotency_key is None:
        return None
    with transaction.atomic():
        lock_user(user)
        current = None if cart is None else locked_cart(cart)
        replay = _replay_by_key(
            user,
            owner,
            idempotency_key,
            cart_items,
            coupon,
            body,
            request=request,
            cart=current,
        )
        if replay is not None:
            return replay
        if current is None:
            return Response(
                {"error": "Cart is empty"}, status=status.HTTP_400_BAD_REQUEST
            )
        return None


def _bind_key_if_keyless(duplicate, idempotency_key):
    """Conditional UPDATE that binds a key only while the row is keyless.

    task: T-20261206-002
    """
    bound = Order.objects.filter(pk=duplicate.pk, idempotency_key__isnull=True).update(
        idempotency_key=idempotency_key
    )
    if bound:
        duplicate.idempotency_key = idempotency_key


def _collapse_onto_duplicate(
    duplicate, idempotency_key, user, owner=None, request=None, cart=None
):
    """The 200 collapse for a duplicate, and the key adoption it may need.

    Returns None when the submission must continue to the keyed probe and
    creation.

    task: T-20261206-002
    A guest duplicate is disclosed only to its token holder or to the session
    that placed it; a cross-session caller with only the email gets the same
    uniform miss as any other non-owner.
    """
    if owner is None:
        # Compatibility for a direct account-path caller (the train-2 log pin
        # drives this helper with the account user); production callers pass
        # the owner scope explicitly.
        owner = {"user": user}
    if idempotency_key is None:
        if _guest_replay_refused(user, request, duplicate, cart):
            logger.info(
                "Checkout dedup: guest replay of order %s refused (no proof)",
                duplicate.id,
            )
            return order_not_found()

        # Benign double-submit retry, so INFO: a WARNING here would
        # spam the log on every impatient re-click (same judgement
        # as verify_payment's already-processed skip).
        logger.info(
            "Checkout dedup: order %s replayed (identical pending submission)",
            duplicate.id,  # task: T-20261118-009: order pk, not customer name
        )

        # Scoped by `owner` above AND by `_same_purchase`, so this
        # can only ever hand back a submission that agrees with the
        # caller's own identity, on the complete shipping payload,
        # on the delivery option, on the cart contents and on the
        # coupon, inside the dedup window -- five independent
        # agreements, which is what "the same purchase attempt"
        # means for a double-click or a client retry.
        return _checkout_response(duplicate, status.HTTP_200_OK)

    # [R-9.3.14] A keyed retry may adopt only a still-keyless
    # candidate. A candidate another key already owns is a
    # different submission, so it falls through to the keyed probe
    # (and creation) instead of resolving this key to that order.
    #
    # task: T-20261210-006
    # That fall-through must happen before the ownership check: a
    # candidate bound to a different key is never disclosed or adopted
    # here, so a cross-session caller naming its own key needs no proof
    # against it. The proof guard below still covers the keyless
    # adoption and same-key replay cases, and _replay_by_key re-checks
    # proof when the submitted key itself matches.
    if duplicate.idempotency_key not in (None, idempotency_key):
        return None

    if _guest_replay_refused(user, request, duplicate, cart):
        logger.info(
            "Checkout idempotency: guest replay of order %s refused (no proof)",
            duplicate.id,
        )
        return order_not_found()

    if duplicate.idempotency_key is None:
        # task: T-20261120-006
        # An account serializes key adoption on its user row. A guest has no
        # user row to lock (and must never lock one anonymously); its cart row
        # is already locked, while the (guest_email, key) unique constraint is
        # the cross-session authority.
        lock_user(user)

        duplicate.refresh_from_db(fields=["idempotency_key"])

        # task: IDEM-20261117-local-001
        # The user-row lock excludes every other keyed writer, so a key that
        # already owns an order is read here, never re-bound: the keyed probe
        # that follows answers with that order.
        if duplicate.idempotency_key is None and not (
            Order.objects.filter(**owner, idempotency_key=idempotency_key).exists()
        ):
            _bind_key_if_keyless(duplicate, idempotency_key)

    return None


def _replay_by_key(
    user, owner, idempotency_key, cart_items, coupon, body, request=None, cart=None
):
    """The keyed-replay collapse: the 200 when this key already owns an order.

    [R-9.3.14]/[R-9.3.19] SPEC-9-01: key-based replay collapse. An authenticated
    caller's user row is locked first so two cross-session submissions carrying
    the same key serialize here -- the loser's probe runs only after the winner
    committed, which makes the probe-then-bind race-free (the
    (user, idempotency_key) unique constraint stays the last-resort authority).
    This composes behind the SPEC-21-1 guard that runs before it, which stays
    the first line of defence for keyless same-session double-clicks: an account
    keyed replay collapses onto the original order regardless of payload drift,
    the dedup window, or a settled first attempt, and never mints a second
    order_number.

    A guest key still names one purchase attempt, so a replay whose cart,
    coupon, shipping payload or delivery option differs is a 409 conflict
    instead of collapsing onto the original order. The caller already holds the
    guest's cart-row lock, and there is no anonymous user row to lock.

    task: T-20261206-002
    For a guest, the key and email are not proof of ownership: disclosure
    requires the token or the session whose cart was bound to the replay.
    """
    if idempotency_key is None:
        return None

    lock_user(user)

    replay = (
        Order.objects.filter(**owner, idempotency_key=idempotency_key)
        .prefetch_related("items")
        .first()
    )

    if replay is not None:
        # task: T-20261206-002
        if _guest_replay_refused(user, request, replay, cart):
            logger.info(
                "Checkout idempotency: guest replay of order %s refused (no proof)",
                replay.id,
            )
            return order_not_found()

        # task: T-20261120-006
        if user is None and not _same_purchase(replay, cart_items, coupon, body):
            return Response(
                {"error": "idempotency_key_conflict"},
                status=status.HTTP_409_CONFLICT,
            )

        # A guest's (email, key) pair proves no account identity, so only a
        # whole-purchase match above makes this the same submission.
        #
        # Benign keyed retry, so INFO: same judgement as the dedup
        # guard's collapse log above.
        logger.info(
            "Checkout idempotency: order %s replayed (Idempotency-Key)",
            replay.id,  # task: T-20261118-009: order pk, not customer name
        )

        # task: PR356-r5 -- SC-3.6: the raw guest token is disclosed only in
        # the original 201 response, never on a keyed replay -- even to the
        # proven guest above. That proof decides whether the order identity is
        # disclosed at all; a client whose 201 was lost recovers the
        # credential through the single-use claim code mailed to the order's
        # inbox (guest/recovery -> guest/claim), not by replaying the key.
        return _checkout_response(replay, status.HTTP_200_OK)

    if user is None:
        # F6b: conversion clears the guest identity (guest_email/guest_token)
        # and the checkout key the probes above key on, so an identical keyed
        # replay of a converted order would otherwise mint a duplicate. The
        # placing session's proof (ids + the guest email each was minted
        # under) plus a whole-purchase match names that converted submission
        # in this guest namespace; answer the uniform miss and disclose
        # nothing. Another guest namespace, or an account order merely
        # sharing the key, is an independent submission and never matches.
        placed_ids = (
            request.session.get(GUEST_ORDER_SESSION_KEY, [])
            if request is not None
            else []
        )
        recorded_emails = (
            request.session.get(GUEST_ORDER_EMAILS_SESSION_KEY, {})
            if request is not None
            else {}
        )
        submitted_email = owner.get("guest_email") if isinstance(owner, dict) else None
        converted_candidates = list(
            Order.objects.filter(
                pk__in=placed_ids,
                user__isnull=False,
            ).prefetch_related("items")
        )
        # A placing session from before email recording has the id but no
        # email entry; the conversion audit fingerprint matches the submitted
        # namespace instead. No session proof, no match either way.
        fingerprints = _converted_guest_fingerprints(
            [candidate.pk for candidate in converted_candidates]
        )
        if any(
            (
                (
                    submitted_email
                    and recorded_emails.get(str(candidate.pk)) == submitted_email
                )
                or (
                    submitted_email
                    and fingerprints.get(candidate.pk)
                    == guest_email_fingerprint(candidate.pk, submitted_email)
                )
            )
            and _same_purchase(candidate, cart_items, coupon, body)
            for candidate in converted_candidates
        ):
            return order_not_found()

    return None


def _resolve_adapter_amount(body, cart_items, merchandise_total, line_variants=None):
    """Carrier quote for checkout; callers run this OUTSIDE any tx/lock (PR215-delta1).

    F3: the COD flag is server-derived from the validated payment_method
    (_requested_payment_method - the same parser _place_order rejects
    invalid values through), never the F2 pre-F3 cod=False hardcode and
    never a raw client flag: an invalid value parses to None here, which
    prices prepaid, while _place_order has already refused it with a 400.
    """
    threshold = settings.SHIPPING_FREE_THRESHOLD
    if threshold is not None and merchandise_total >= threshold:
        return None
    return adapter_shipping_amount(
        postal_code=body.get("pincode"),
        weight_grams=resolved_lines_weight_grams(cart_items, line_variants),
        cod=_requested_payment_method(body)[0] == PAYMENT_METHOD_COD,
    )


def _price_delivery(
    user,
    body,
    cart_items,
    coupon,
    merchandise_total,
    line_variants=None,
    adapter_amount=_ADAPTER_NOT_RESOLVED,
    lock=True,
):
    """Price the delivery inside the caller's atomic block.

    Returns ``(shipping_quote, shipping_amount, shipping_method_id,
    shipping_method_code, total_amount)``.

    [R-1.07] SPEC-1-B05: price the delivery, HERE - after both collapse
    guards and inside the same atomic block as the order row, so a
    rolled-back checkout takes the shipping cost with it and a collapse can
    never reprice an order that already exists.

    The inputs are the destination the customer typed and the delivery
    OPTION they picked (a method code). Nothing the client sent is read as
    an amount - `shipping_amount`, `shipping_cost`, `shipping` and
    `total_amount` have no reader anywhere in this path, so a forged
    `shipping_amount: 0` cannot reach the total. `lock=True` row-locks the
    matched rate, so a staff edit committing mid-checkout cannot tear the
    amount the order is charged.
    """
    # F2 hybrid: adapter_amount (PR215-delta1: resolved pre-lock by the
    # caller) replaces the static amount below; None keeps the static rate.
    # F3: that pre-lock resolution derives its COD flag server-side from
    # the validated payment_method (see _resolve_adapter_amount).
    # PR215-delta1: checkout passes a pre-lock resolved amount; the sentinel
    # path serves direct callers only and must not run under a lock/tx.
    if adapter_amount is _ADAPTER_NOT_RESOLVED:
        adapter_amount = _resolve_adapter_amount(
            body, cart_items, merchandise_total, line_variants
        )
    shipping_quote = quote_shipping(
        region=body.get("state"),
        postal_code=body.get("pincode"),
        merchandise_total=merchandise_total,
        method_code=_requested_shipping_code(body),
        lock=lock,
    )

    # A quote of None means the store has configured no shipping at
    # all - a real zero charge recorded as one, never a rate of zero
    # standing in for "we could not price this".
    shipping_amount = (
        shipping_quote.amount if shipping_quote is not None else Decimal("0.00")
    )
    if (
        adapter_amount is not None
        and shipping_quote is not None
        and not shipping_quote.free_shipping
    ):
        shipping_amount = adapter_amount
    # A free delivery charge comes from either waiver, and both land
    # on the ONE order-level amount: a merchant-set product flag
    # (SPEC-C-04) or a free-shipping coupon. Convergence here is what
    # keeps the pair from double-counting: there is a single charge
    # to zero, so applying both is byte-identical to applying one.
    #
    # ANY qualifying merchandise line is enough (the spec's first
    # option): the cart has one delivery cost, and a line advertised
    # as shipping free is the reason to waive it. Flip the predicate
    # to ``all(...)`` to require every line to qualify; nothing else
    # in this block changes.
    #
    # The quote above still ran, so an unserviceable destination is
    # still refused -- these waivers waive the charge, not the
    # service -- and only the AMOUNT is zeroed. The quoted method is
    # retained exactly as before, which is what tells this zero apart
    # from the no-shipping-configured zero where the method is null.
    free_delivery = any(item.product.free_shipping for item in cart_items) or (
        coupon is not None and coupon.discount_type == Coupon.FREE_SHIPPING
    )
    if free_delivery:
        shipping_amount = Decimal("0.00")
    shipping_method_id = (
        shipping_quote.method_id if shipping_quote is not None else None
    )
    # [R-8.13] The delivery-option label is snapshotted beside the FK
    # (spec 8.3: an order retains what was actually purchased), so the
    # order still names the option it was charged for after the method
    # row is deleted. Empty exactly when the FK is null for the other
    # reason - the store had no shipping configured - which is what
    # keeps those two cases tellable apart.
    shipping_method_code = (
        shipping_quote.method_code if shipping_quote is not None else ""
    )
    if shipping_quote is None and lock:
        # The silent zero, made audible (SPEC-1-B05): this order is
        # being accepted with no delivery charge because the store has
        # no active shipping method, and nothing else in the request
        # or the response says so. WARNING rather than INFO because
        # the cost is silent revenue, and one line per order placed is
        # a rate an operator can act on - a merchant who sees it can
        # run `manage.py seed_shipping_methods`. The 201 is unchanged:
        # refusing the order is a different decision than this task
        # makes, and a store that has not configured shipping yet is
        # not broken. `shipping_amount` stays the honest 0.00.
        logger.warning(
            "Checkout priced with NO shipping charge for user=%s: the store "
            "has no active shipping method configured (seed one with "
            "`manage.py seed_shipping_methods` to start charging)",
            # task: T-20261118-009: pk, not username; a guest has no user row.
            user.pk if user is not None else "guest",
        )
    total_amount = quantize_money(merchandise_total + shipping_amount)

    return (
        shipping_quote,
        shipping_amount,
        shipping_method_id,
        shipping_method_code,
        total_amount,
    )


def _resolve_tax(body, cart_items, unit_prices, line_variants):
    """``(policy, lines, error)`` for the submission; all None with tax off."""
    # Resolved pre-lock; the pure quote runs inside the transaction. A failure
    # is raised there too, so a keyed replay is answered first.
    tax_policy = None
    tax_lines = None
    tax_error = None
    if tax_enabled():
        try:
            regime = regime_for()
            tax_lines = taxable_lines(
                cart_items=cart_items,
                unit_prices=unit_prices,
                line_variants=line_variants,
                regime=regime,
            )
            tax_policy = resolve_policy(
                body=body,
                lines=tax_lines,
                currency=settings.DEFAULT_CURRENCY,
                as_of=timezone.localdate(),
                regime=regime,
            )
            if tax_policy.regime and tax_policy.regime != regime.code:
                tax_lines = taxable_lines(
                    cart_items=cart_items,
                    unit_prices=unit_prices,
                    line_variants=line_variants,
                    regime=regime_for(tax_policy.regime),
                )
        except (TaxRateUnavailable, TaxUnavailable, InvalidTaxInput) as exc:
            tax_error = exc

    return tax_policy, tax_lines, tax_error


def _price_order(
    user,
    body,
    cart_items,
    coupon,
    discount_amount,
    merchandise_total,
    line_variants,
    adapter_amount,
    payment_method,
    tax_policy,
    tax_lines,
    tax_error,
    lock=True,
):
    """``(delivery, tax_quote)``, the one place an order total is computed.

    ``delivery`` is ``_price_delivery``'s tuple with tax in the total. Raises
    every pricing refusal, the COD switch and cap included.
    """
    # Replays answer before pricing, so placed COD orders are still returned.
    if payment_method == PAYMENT_METHOD_COD and not settings.COD_ENABLED:
        raise _CodDisabled

    shipping = _price_delivery(
        user,
        body,
        cart_items,
        coupon,
        merchandise_total,
        line_variants,
        adapter_amount=adapter_amount,
        lock=lock,
    )

    # Before any order row exists, so a refusal rolls back whole.
    tax_quote = None
    if tax_error is not None:
        raise tax_error
    if tax_policy is not None:
        tax_quote = quote_order_tax(
            policy=tax_policy,
            lines=tax_lines,
            discount_amount=discount_amount,
            shipping_amount=shipping[1],
        )
        shipping = shipping[:4] + (quantize_money(shipping[4] + tax_quote.tax_payable),)

    # F3 cap: judged on the priced total (shipping[4]) inside the block, so a
    # refusal rolls back whole like a shipping refusal. At the cap is allowed;
    # above it is a 400, never a partial row.
    if payment_method == PAYMENT_METHOD_COD:
        cap = quantize_money(settings.COD_MAX_ORDER_TOTAL)
        if shipping[4] > cap:
            raise _CodTotalOverCap

    return shipping, tax_quote


def quote_cod_total(request, body):
    """What a COD checkout of the caller's cart would charge now, or None when it
    would be refused. Read only; checkout stays the authority."""
    if not PINCODE_PATTERN.fullmatch(body["pincode"]):
        return None
    cart, cart_items, rejection = _resolve_checkout_cart(request)
    if rejection is not None:
        return None
    (
        delisted,
        unavailable,
        subtotal_amount,
        unit_prices,
        line_variants,
        shape_rejection,
    ) = _scan_cart_lines(cart_items)
    if _cart_line_rejection(delisted, unavailable, shape_rejection) is not None:
        return None
    coupon, discount_amount, rejection = _resolve_checkout_coupon(
        body, cart, subtotal_amount
    )
    if rejection is not None:
        return None

    body = {**body, "payment_method": PAYMENT_METHOD_COD}
    merchandise_total = subtotal_amount - discount_amount
    tax_policy, tax_lines, tax_error = _resolve_tax(
        body, cart_items, unit_prices, line_variants
    )
    try:
        shipping, _tax_quote = _price_order(
            request.user if request.user.is_authenticated else None,
            body,
            cart_items,
            coupon,
            discount_amount,
            merchandise_total,
            line_variants,
            _resolve_adapter_amount(body, cart_items, merchandise_total, line_variants),
            PAYMENT_METHOD_COD,
            tax_policy,
            tax_lines,
            tax_error,
            lock=False,
        )
    except (
        _CodDisabled,
        _CodTotalOverCap,
        ShippingUnavailable,
        UnknownRegion,
        NoMatchingTaxRule,
        InvalidTaxInput,
        TaxRateUnavailable,
        TaxUnavailable,
    ):
        return None
    return shipping[4]


def _create_order_row(
    user,
    guest_email,
    body,
    coupon,
    discount_amount,
    shipping,
    payment_method,
    tax=None,
):
    """Mint the order row, retrying lost number/token races in savepoints.

    [R-8.4] The order number and, for a guest, the retrieval token are minted
    inside the caller's atomic block, so a rolled-back checkout never burns
    either. Each attempt runs in a savepoint: a lost race (another connection
    committed the same candidate) rolls back only the failed insert and the next
    turn regenerates from committed state. Same-session replays never reach this
    loop -- the dedup guard above returns first.
    """
    (
        _quote,
        shipping_amount,
        shipping_method_id,
        shipping_method_code,
        total_amount,
    ) = shipping
    for attempt in range(ORDER_NUMBER_ATTEMPTS):
        candidate = _generate_order_number()
        # task: T-20261120-006
        # 32 random bytes -> a 43-char URL-safe bearer credential. Regenerated
        # on every attempt, so a unique-token collision retries in the same
        # savepoint that rolls back the failed insert.
        guest_token = secrets.token_urlsafe(32) if user is None else None
        try:
            with transaction.atomic():
                order = Order.objects.create(
                    user=user,
                    # The two-owner constraint: an account row carries
                    # the empty guest_email (never NULL) and no
                    # guest_token; a guest row carries its canonical email
                    # and the freshly minted token.
                    guest_email=guest_email,
                    guest_token=guest_token,
                    full_name=body.get("full_name"),
                    phone=body.get("phone"),
                    address=body.get("address"),
                    city=body.get("city"),
                    state=body.get("state"),
                    pincode=body.get("pincode"),
                    coupon=coupon,
                    # F3: a COD row is born cod_pending (cash promised at the
                    # door); a prepaid row keeps the gateway's pending.
                    payment_method=payment_method,
                    payment_status=(
                        "cod_pending"
                        if payment_method == PAYMENT_METHOD_COD
                        else "pending"
                    ),
                    discount_amount=discount_amount,
                    shipping_method_id=shipping_method_id,
                    shipping_method_code=shipping_method_code,
                    shipping_amount=shipping_amount,
                    total_amount=total_amount,
                    tax_amount=tax.tax_total if tax is not None else Decimal("0.00"),
                    tax_inclusive=tax.inclusive if tax is not None else True,
                    order_number=candidate,
                )
        except IntegrityError:
            # Lost the number (or guest-token) race: a unique constraint
            # rejected the candidate, so the savepoint above rolled the
            # failed insert back and this transaction stays usable for the
            # retry. The bound is a safety net, not the expected path:
            # one retry converges because the collision window is a
            # single insert.
            if attempt == ORDER_NUMBER_ATTEMPTS - 1:
                raise
            continue
        break
    return order


def _record_order_status_event(user, order):
    """Open the order's transition trail: none -> pending, in the caller's tx.

    [R-10.12]/[R-10.17] SPEC-10-02: creation is the lifecycle's first
    transition (no source state -> pending), so the audit trail opens
    here — inside the same outer atomic block as the order row, the
    minted number, the snapshots and the key binding. A rolled-back
    checkout leaves no order and no event; the actor is the customer
    who placed the order (NULL for a guest, like StockMovement.created_by).
    """
    OrderStatusEvent.objects.create(
        order=order,
        from_status=None,
        to_status=order.status,
        actor=user,
        trigger=TRIGGER_ORDER_CREATE,
    )


def _bind_order_key(order, idempotency_key):
    """Bind the submission key inside the atomic block that minted the order.

    [R-9.3.14] SPEC-9-01: bind the submission key to the freshly
    minted order inside this same transaction, so a later replay's
    probe above finds it and collapses. The write is an UPDATE of the
    row this transaction just created, after the probe proved no
    committed order holds (owner, key) and with the user-row (account) or
    cart-row (guest) lock excluding a concurrent keyed writer on the same
    session -- so the unique constraint cannot reject here on that path.
    """
    if idempotency_key is not None:
        order.idempotency_key = idempotency_key
        order.save(update_fields=["idempotency_key"])


def _snapshot_order_items(order, cart_items, unit_prices, line_variants=None):
    """Freeze each cart line onto the order as an OrderItem row.

    Inventory, coupon usage, and cart cleanup occur only after the payment
    provider confirms this specific order, so creation snapshots what was
    bought without touching any of them.

    task: T-20261206-002
    The frozen price is the same variant-derived public price the checkout
    total used; a named cart variant is frozen as the line's identity.

    task: T-20261210-006
    ``unit_prices`` is the scan's resolved price per cart line: the line is
    frozen at the price the total charged, even if the catalogue moved
    between the scan and this snapshot.

    Returns the created rows keyed by the cart line id (as a string, the tax
    quote's line key), so the tax snapshot can attach to them.
    """
    items_by_key = {}
    for cart_item in cart_items:
        product = cart_item.product
        if line_variants is not None:
            variant = line_variants.get(cart_item.id)
        else:
            variant, _ambiguous = _resolve_line_variant(cart_item)
        # Display snapshots follow the variant the customer NAMED; the FK
        # follows the resolved authority. A legacy line resolved to a
        # sole variant keeps the legacy display (empty sku, product
        # name), so backfilled products render exactly as before.
        named_variant = cart_item.variant
        quantity = cart_item.quantity

        price = unit_prices[cart_item.id]

        item_subtotal = price * quantity

        item = OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            # A legacy product-only line keeps the empty sku and the product
            # name; a variant-selected line freezes the variant it bought.
            sku=named_variant.sku if named_variant is not None else "",
            variant_name=(
                named_variant.name if named_variant is not None else product.name
            ),
            variant=variant,
            price=price,
            quantity=quantity,
            subtotal=item_subtotal,
        )
        items_by_key[str(cart_item.id)] = item
    return items_by_key


def _record_order_trail(user, order, cart_items, coupon, shipping):
    """The ORDER_CREATED business-event row.

    [R-7.20] Business-event trail: the order's creation is recorded in
    the same transaction as the order rows, so a rolled-back checkout
    leaves no phantom trail row and a committed order is never
    trail-less.
    """
    shipping_quote = shipping[0]
    shipping_amount = shipping[1]

    AuditEvent.record(
        AuditEvent.EventType.ORDER_CREATED,
        actor=user,
        order=order,
        detail={
            "order_id": order.id,
            "total_amount": str(order.total_amount),
            "coupon": coupon.code if coupon else None,
            "item_count": len(cart_items),
            # [R-1.07] What the order was charged to deliver it, in the
            # same trail row: the delivery charge is money like any other
            # and a reconciliation asks "what did this order cost" of
            # the trail, not only of the order row.
            "shipping_method": shipping_quote.method_code
            if shipping_quote is not None
            else None,
            "shipping_amount": str(shipping_amount),
        },
    )


_CHECKOUT_REQUEST = inline_serializer(
    name="CheckoutRequest",
    fields={
        "full_name": serializers.CharField(),
        "phone": serializers.CharField(),
        "address": serializers.CharField(),
        "city": serializers.CharField(),
        "state": serializers.CharField(),
        "pincode": serializers.CharField(),
        "guest_email": serializers.EmailField(
            required=False,
            help_text="Required for an anonymous guest checkout; ignored "
            "for an authenticated caller.",
        ),
        "coupon_code": serializers.CharField(required=False, allow_blank=True),
        "shipping_method": serializers.CharField(
            required=False,
            allow_blank=True,
            help_text="Delivery option code only, never an amount.",
        ),
        "payment_method": serializers.ChoiceField(
            choices=[PAYMENT_METHOD_PREPAID, PAYMENT_METHOD_COD],
            required=False,
            help_text="Absent means prepaid.",
        ),
        "expected_total": serializers.CharField(
            required=False,
            help_text="The total shown to the shopper, as a decimal string. "
            "A different priced total answers 409 total_changed and places "
            "nothing.",
        ),
    },
)
_APPLY_COUPON_REQUEST = inline_serializer(
    name="ApplyCouponRequest",
    fields={
        "code": serializers.CharField(),
    },
)


@extend_schema(
    request=_CHECKOUT_REQUEST,
    parameters=[
        OpenApiParameter(
            name=IDEMPOTENCY_KEY_HEADER,
            type=str,
            location=OpenApiParameter.HEADER,
            required=True,
            description="Required submission key (max 128 chars); a missing "
            "or blank key is refused 400, and a retry with the same key "
            "collapses onto the order it placed.",
        )
    ],
    responses={
        200: OrderSerializer,
        201: OrderSerializer,
        400: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
        503: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
# AllowAny is deliberate: an anonymous caller is a guest checkout, not DRF's
# generic 401. An authenticated caller is still scoped to their own orders.
@permission_classes([AllowAny])
@throttle_scope("checkout_guest")
@_maintenance_gated
@map_deadlock_exhaustion
def create_order(request):

    # Same key means the SAME submission; the atomic block dedupes on
    # (owner, key). The key is REQUIRED at this HTTP entry (#122 C3):
    # a missing/blank header is a 400 before any order work, so a keyless
    # request can never create a payable order. The internal dedup
    # helpers below keep their None branches for direct callers.
    raw_key = request.headers.get(IDEMPOTENCY_KEY_HEADER) or ""

    if not raw_key.strip():
        return Response(
            {"error": "Idempotency-Key header is required"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if len(raw_key) > IDEMPOTENCY_KEY_MAX_LENGTH:
        return Response(
            {"error": "Idempotency-Key is too long"}, status=status.HTTP_400_BAD_REQUEST
        )

    # The key is stored and later replayed by an equality query, so a value
    # carrying controls (NUL crashes PostgreSQL), whitespace or non-ASCII
    # confusables is refused here -- before any DB write -- rather than at
    # the INSERT/ORM query. See IDEMPOTENCY_KEY_PATTERN. The allowlist runs
    # on the header EXACTLY as received: ``str.strip()`` would hide
    # non-ASCII edge whitespace (e.g. NBSP) that the documented token
    # forbids, so stripping is used only for the blank check above.
    if not IDEMPOTENCY_KEY_PATTERN.fullmatch(raw_key):
        return Response(
            {
                "error": (
                    "Idempotency-Key may contain only letters, digits, "
                    "'.', '_', ':' and '-'"
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    idempotency_key = raw_key

    # Deadlock retry (#115) wraps the whole placement so each attempt
    # re-resolves and revalidates the cart: a concurrent payment capture
    # may have emptied the cart while a deadlocked attempt rolled back.
    return with_deadlock_retries(_place_order, request, idempotency_key, attempts=3)


def _place_order(request, idempotency_key, _stale_retried=False):
    """Read and validate the submission, then hand it to the atomic writer."""

    body = _object_body(request.data)

    # The storefront validates the TRIMMED pincode but submits the field as
    # typed (AddressForm), and shipping pricing always normalized it: trim it
    # once here so the format check, the shipping quote and the persisted
    # Order.pincode all agree on the same value. A non-string (JSON list,
    # number) is left untouched for _validate_checkout_payload to refuse.
    # copy() keeps the mapping TYPE: a form-encoded body is a QueryDict whose
    # scalar lookups return the last value, and rebuilding it as a plain dict
    # (``{**body}``) would expose the stored lists instead.
    if isinstance(body.get("pincode"), str):
        body = body.copy()
        body["pincode"] = body["pincode"].strip()

    # [R-1.13] Who this submission belongs to, settled once and reused by
    # every writer below (dedup probe, key binding, the row, the status
    # event and the stock holds), so no two of them can disagree about it.
    # An account caller ignores a body-supplied guest_email; an anonymous
    # caller's canonical guest_email is the guest half of the owner (the
    # Meta constraint allows exactly one owner per row).
    if request.user.is_authenticated:
        user = request.user
        guest_email = ""
        owner = {"user": user}
    else:
        user = None
        guest_email, rejection = _canonical_guest_email(body)
        if rejection is not None:
            return rejection
        owner = {"user__isnull": True, "guest_email": guest_email}

    cart, cart_items, rejection = _resolve_checkout_cart(request)
    if rejection is not None:
        replay = _replay_placed_cod(request, user, owner, idempotency_key, cart, body)
        return replay or rejection

    rejection = _validate_checkout_payload(body)
    if rejection is not None:
        return rejection

    payment_method, rejection = _requested_payment_method(body)
    if rejection is not None:
        return rejection

    _shown, rejection = _expected_total(body)
    if rejection is not None:
        return rejection

    (
        delisted,
        unavailable,
        subtotal_amount,
        unit_prices,
        line_variants,
        shape_rejection,
    ) = _scan_cart_lines(cart_items)

    rejection = _cart_line_rejection(delisted, unavailable, shape_rejection)
    if rejection is not None:
        return rejection

    coupon, discount_amount, rejection = _resolve_checkout_coupon(
        body, cart, subtotal_amount
    )
    if rejection is not None:
        return rejection

    # Still the MERCHANDISE total; shipping is added below so a replay never
    # reprices an order that already exists.

    merchandise_total = subtotal_amount - discount_amount

    tax_policy, tax_lines, tax_error = _resolve_tax(
        body, cart_items, unit_prices, line_variants
    )

    # PR215-delta1: carrier HTTP (login+serviceability) resolves HERE, before
    # the cart-row lock; inputs are this same pre-lock scan the order snapshots.
    # A COD order the switch refuses (_price_order) asks no carrier first.
    cod_off = payment_method == PAYMENT_METHOD_COD and not settings.COD_ENABLED
    adapter_amount = (
        None
        if cod_off
        else _resolve_adapter_amount(body, cart_items, merchandise_total, line_variants)
    )

    result = _create_order_atomically(
        user,
        guest_email,
        owner,
        cart,
        cart_items,
        body,
        coupon,
        discount_amount,
        merchandise_total,
        idempotency_key,
        request,
        unit_prices,
        line_variants,
        payment_method,
        adapter_amount=adapter_amount,
        tax_policy=tax_policy,
        tax_lines=tax_lines,
        tax_error=tax_error,
    )
    if result is not _STALE_CART:
        return result
    # The cart changed under this submission (typically a capture settled the
    # order it belongs to). Answer the keyed replay from the purchase this
    # attempt already validated before the snapshot is lost; a guest still
    # needs the session/token proof and the whole-purchase match.
    replay = _replay_stale_cart(
        request, user, owner, idempotency_key, cart, cart_items, coupon, body
    )
    if replay is not None:
        return replay
    if _stale_retried:
        return Response(
            {"error": "Cart changed while placing the order; retry"},
            status=status.HTTP_409_CONFLICT,
        )
    # Re-resolve and reprice the cart as it is now. One retry, then the 409.
    return _place_order(request, idempotency_key, _stale_retried=True)


def _create_order_atomically(
    user,
    guest_email,
    owner,
    cart,
    cart_items,
    body,
    coupon,
    discount_amount,
    merchandise_total,
    idempotency_key,
    request,
    unit_prices,
    line_variants=None,
    payment_method=PAYMENT_METHOD_PREPAID,
    adapter_amount=_ADAPTER_NOT_RESOLVED,
    tax_policy=None,
    tax_lines=None,
    tax_error=None,
    _race_retried=False,
):
    """Create the order and its rows, or return the collapse/refusal response.

    The whole block is wrapped in the try so a shipping refusal PROPAGATES
    out of it and rolls it back whole, rather than being answered from
    inside it: a return from inside an atomic block commits whatever the
    block had already written, and "shipping could not be priced" must
    never leave a partial order behind (an order with no shipping cost is
    a free shipment).
    """
    try:
        with transaction.atomic():
            # Canonical order (docs/conventions.md, "Lock order"): the user
            # row outermost. The idempotency writers below hold it while they
            # probe/bind an order; a capture checks its audit rows' user FK at
            # COMMIT, so acquiring it first turns that into one wait, not a
            # cycle.
            lock_user(user)

            # Serialize same-session submissions on the cart row, so the loser
            # re-runs dedup after the winner commits; no new lock-order cycle.
            # A sign-in merge can delete this cart while we wait for its row:
            # then answer the keyed replay from the validated purchase, else
            # the ordinary empty-cart refusal - never a DoesNotExist 500
            # (_replay_stale_cart documents the same answer).
            snapshot_coupon_id = cart.coupon_id
            current = locked_cart(cart)
            if current is None:
                replay = _replay_stale_cart(
                    request,
                    user,
                    owner,
                    idempotency_key,
                    cart,
                    cart_items,
                    coupon,
                    body,
                )
                if replay is not None:
                    return replay
                return Response(
                    {"error": "Cart is empty"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            cart = current

            # The lines were read before this transaction and a capture may
            # have cleared them while this request waited. The locked cart is
            # the authority: never place an order from a snapshot it no longer
            # matches (the caller re-resolves once).
            if _cart_snapshot_changed(cart, cart_items, snapshot_coupon_id):
                return _STALE_CART

            if (
                user is None
                and idempotency_key is None
                and connection.vendor == "postgresql"
            ):
                # Keyless cross-session race (#82 F6a): each session locks
                # only its own cart, so two same-email keyless submissions
                # can both miss the dedup probe below and mint two orders.
                # Serialize same-email keyless guest placements on an
                # advisory lock; the loser re-probes after the winner
                # commits, so the concurrent outcome equals the sequential
                # one. A hash collision only delays an unrelated checkout.
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                        [f"guest-checkout:{guest_email}"],
                    )

            duplicate = _find_duplicate_pending_order(owner, cart_items, coupon, body)

            if duplicate is not None:
                rejection = _collapse_onto_duplicate(
                    duplicate, idempotency_key, user, owner, request, cart
                )
                if rejection is not None:
                    return rejection

            rejection = _replay_by_key(
                user,
                owner,
                idempotency_key,
                cart_items,
                coupon,
                body,
                request=request,
                cart=cart,
            )
            if rejection is not None:
                return rejection

            # Re-check AFTER the probes: a capture that committed between the
            # first check and the pending-order probe is no longer pending, so
            # the probe cannot be the authority on a cart that changed under
            # it. Returning _STALE_CART routes the caller through the keyed
            # replay with this validated purchase before re-resolving.
            if _cart_snapshot_changed(cart, cart_items, snapshot_coupon_id):
                return _STALE_CART

            # Canonical lock order (docs/conventions.md, "Lock order"):
            # product rows before shipping rows. A capture locks products
            # first and its deferred FKs can ask for a shipping row at
            # COMMIT; pricing first would hold shipping while waiting for
            # the product the capture holds.
            lock_product_rows(cart_items)

            # A COD order takes its lines now (lines follow products in the
            # lock order); a refused placement rolls this back.
            if payment_method == PAYMENT_METHOD_COD:
                CartItem.objects.filter(
                    pk__in=[line.pk for line in cart_items]
                ).delete()

            if coupon is not None:
                # Coupon before shipping (docs/conventions.md, "Lock order"):
                # _reserve_coupon locks it only after the order row, by which
                # time the shipping quote is already held. Re-locking here is
                # the same row, earlier.
                Coupon.objects.select_for_update().get(pk=coupon.pk)

            shipping, tax_quote = _price_order(
                user,
                body,
                cart_items,
                coupon,
                discount_amount,
                merchandise_total,
                line_variants,
                adapter_amount,
                payment_method,
                tax_policy,
                tax_lines,
                tax_error,
            )

            # Raised, so the COD line removal above rolls back with it.
            shown_total, _rejection = _expected_total(body)
            if shown_total is not None and shown_total != shipping[4]:
                raise _TotalChanged(shipping[4])

            order = _create_order_row(
                user,
                guest_email,
                body,
                coupon,
                discount_amount,
                shipping,
                payment_method,
                tax=tax_quote,
            )

            # Bind the cart to the order in the same transaction so the capture
            # path (even a later webhook with no session) can find and empty it.
            cart.order = order
            cart.save(update_fields=["order"])
            claim_cart_lines(
                order, cart_items, taken=payment_method == PAYMENT_METHOD_COD
            )

            # task: T-20261206-002 — remember the placing session so a
            # same-browser retry can prove ownership without the token.
            if user is None:
                _remember_guest_order(request, order)

            _record_order_status_event(user, order)

            _bind_order_key(order, idempotency_key)

            items_by_key = _snapshot_order_items(
                order, cart_items, unit_prices, line_variants
            )

            if tax_quote is not None:
                record_tax_snapshot(
                    order=order,
                    quote=tax_quote,
                    items_by_key=items_by_key,
                )
                assert_order_tax_reconciles(order)

            # Lock the products in id order and enforce the canonical ATS
            # figure before any hold exists. This is the oversell gate:
            # concurrent checkouts serialize on these rows, and the loser
            # is refused before a payment intent can exist.
            order_lines = list(order.items.select_related("product").all())
            lock_available_products(order_lines, exclude_order=order)

            # Mint the checkout's holds in this same block (helper above).
            _mint_order_reservations(order, order_lines, user)

            # Product locks precede the coupon lock, preserving the shared
            # Cart -> Order -> Product id ASC -> Coupon hierarchy.
            _reserve_coupon(coupon, order)

            _record_order_trail(user, order, cart_items, coupon, shipping)

            if user is None and payment_method == PAYMENT_METHOD_COD:
                notifications.enqueue_durable("order.cod_placed", {"order": order})

    except IntegrityError:
        # #82: two cross-session guest checkouts carrying the same
        # (guest_email, idempotency_key) can both pass the probes -- each
        # locks only its own cart -- and collide at the key bind. The
        # transaction rolled back whole; refetch the winner's committed
        # order and collapse onto it (200 without the token for a
        # proof-holding identical purchase, the deterministic key conflict
        # otherwise), never a 500. When BOTH binds abort speculatively no
        # winner is committed yet, so retry the placement once; a second
        # collision with still no winner answers the same 409.
        if idempotency_key is None:
            raise
        winner = (
            Order.objects.filter(**owner, idempotency_key=idempotency_key)
            .prefetch_related("items")
            .first()
        )
        if winner is not None:
            if _guest_replay_refused(user, request, winner, cart) or (
                user is None and not _same_purchase(winner, cart_items, coupon, body)
            ):
                return Response(
                    {"error": "idempotency_key_conflict"},
                    status=status.HTTP_409_CONFLICT,
                )
            logger.info(
                "Checkout idempotency: order %s replayed (Idempotency-Key race)",
                winner.id,
            )
            return _checkout_response(winner, status.HTTP_200_OK)
        if not _race_retried:
            return _create_order_atomically(
                user,
                guest_email,
                owner,
                cart,
                cart_items,
                body,
                coupon,
                discount_amount,
                merchandise_total,
                idempotency_key,
                request,
                unit_prices,
                line_variants,
                adapter_amount=adapter_amount,
                _race_retried=True,
                payment_method=payment_method,
                tax_policy=tax_policy,
                tax_lines=tax_lines,
                tax_error=tax_error,
            )
        return Response(
            {"error": "idempotency_key_conflict"},
            status=status.HTTP_409_CONFLICT,
        )
    except _CodDisabled:
        return Response(
            {
                "error": "Cash on delivery is not available",
                "code": "cod_unavailable",
                "details": {},
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    except _CodTotalOverCap:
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
    except _TotalChanged as exc:
        # The full envelope: the handler would otherwise label it "conflict".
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
    except ShippingUnavailable as exc:
        # The transaction rolled back whole: 400 with the reason, never a 500 and
        # never a silent free shipment.
        return Response(
            {"error": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except UnknownRegion:
        message = "Enter a recognised state or union territory."
        return Response(
            {"error": message, "state": [message]},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except (
        NoMatchingTaxRule,
        InvalidTaxInput,
        TaxRateUnavailable,
        TaxUnavailable,
    ) as exc:
        # Refuse, never charge zero; detail is logged, not echoed.
        logger.warning("Checkout refused: tax could not be priced: %s", exc)
        return Response(
            {"error": TAX_REFUSED_MESSAGE},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except StockUnavailable as exc:
        # The product rows serialized the overlapping checkouts; the loser's
        # order and holds rolled back, so no payment intent can be created.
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
    except _CouponUsageUnavailable as exc:
        # The order row is the reservation and it rolled back with the block, so
        # the loser is refused before any provider intent exists.
        return Response(
            {"error": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )

    response = _checkout_response(
        order,
        status.HTTP_201_CREATED,
        include_guest_token=user is None,
    )
    if user is None:
        # A failed post-commit session write must not replace this response:
        # the guest token in it is the only credential for the order.
        response.guest_credential = True
    return response


@extend_schema(
    auth=[],
    parameters=[
        OpenApiParameter(
            name=GUEST_TOKEN_HEADER,
            type=str,
            location=OpenApiParameter.HEADER,
            required=True,
            description="The guest token minted at checkout; it is the "
            "credential, not the order number.",
        )
    ],
    responses={200: OrderSerializer, 404: ERROR_ENVELOPE_REF},
)
@api_view(["GET"])
# Opened deliberately: a guest has no session, so the 256-bit token is the
# credential and the lookup below only finds the candidate row.
@permission_classes([AllowAny])
def guest_order_detail(request, order_number=None):
    """GET /api/v1/store/orders/guest/[<order_number>/] — a guest's own order."""
    token = guest_token(request)
    if not token or len(token) > GUEST_TOKEN_MAX_LENGTH:
        return _guest_lookup_miss()
    # A NUL/control byte can never match a stored order number and PostgreSQL
    # refuses NUL in text: treat it as absent so the one 404 stands instead of
    # a DataError 500 (#82).
    if order_number is not None and not is_lookup_safe(order_number):
        return _guest_lookup_miss()
    lookup = Order.objects.filter(guest_token=token)
    if order_number is not None:
        lookup = lookup.filter(order_number=order_number)
    order = lookup.first()
    if order is None:
        return _guest_lookup_miss()
    try:
        resolved = resolve_owned_order(request, order.pk)
    except Order.DoesNotExist:
        return _guest_lookup_miss()
    return Response(OrderSerializer(resolved).data)


def _uniform_coupon_rejection():
    """Every coupon failure on the public preview gets this same body and
    status, so the response never reveals whether a code exists."""
    return Response(
        {"error": "Invalid coupon code"}, status=status.HTTP_400_BAD_REQUEST
    )


def validate_redeemable_coupon(code, cart):
    """Shared redeemable gate for the coupon surfaces that resolve against a
    session cart: the full rule set, one uniform body so validation state never
    leaks. Returns ``(coupon, subtotal, None)`` or ``(None, None, rejection)``."""
    if not _is_coupon_code(code):
        return None, None, _uniform_coupon_rejection()

    try:
        coupon = Coupon.objects.get(code__iexact=code)

    except Coupon.DoesNotExist:
        return None, None, _uniform_coupon_rejection()

    now = timezone.now()

    # wt38-delta1 (#236): committed uses alone understated a coupon whose
    # last slot is held -- notably by an aged COD hold that outlives the
    # TTL. Cart/preview refuse on effective uses + live holds (uniform
    # body); the locked checkout admission stays authoritative.
    if (
        not coupon.active
        or now < coupon.valid_from
        or now > coupon.valid_until
        or (
            coupon.usage_limit is not None
            and coupon_committed_uses(coupon) + valid_coupon_hold_count(coupon)
            >= coupon.usage_limit
        )
    ):
        return None, None, _uniform_coupon_rejection()

    subtotal = Decimal("0.00")

    for item in cart.items.select_related("product", "variant"):
        # task: T-20261206-002 — preview and checkout share the public
        # variant-derived price, so a minimum-order or discount decision
        # cannot be made against the stale product column. A named
        # variant line previews at that variant's price, like checkout.
        price = _public_unit_price(item.product, item.variant)
        if price is None:
            continue
        subtotal += price * item.quantity

    if subtotal < coupon.minimum_order_amount:
        return None, None, _uniform_coupon_rejection()

    return coupon, subtotal, None


def coupon_merchandise_discount(coupon, subtotal):
    """The merchandise discount ``coupon`` grants on ``subtotal``, the one place
    the coupon-type math lives. A free-shipping coupon always returns 0.00: its
    waiver applies to the delivery quote instead."""
    if coupon.discount_type == Coupon.FREE_SHIPPING:
        return Decimal("0.00")

    if coupon.discount_type == "percentage":
        discount = quantize_money((subtotal * coupon.discount_value) / Decimal("100"))

        if coupon.maximum_discount is not None:
            discount = min(discount, coupon.maximum_discount)

    else:
        discount = coupon.discount_value

    return min(discount, subtotal)


@extend_schema(
    request=_APPLY_COUPON_REQUEST,
    responses={
        200: CouponPreviewSerializer,
        400: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
# Public: the coupon is validated against the guest's session cart.
@permission_classes([AllowAny])
@throttle_scope("coupon")
def apply_coupon(request):

    code = _object_body(request.data).get("code")

    if not code:
        return Response(
            {"error": "Coupon code is required"}, status=status.HTTP_400_BAD_REQUEST
        )

    # Resolve the cart first, so a cartless caller cannot probe code existence
    # by seeing the coupon error instead of the cart error.
    cart = resolve_cart(request, create=False)

    if cart is None:
        return Response({"error": "Cart not found"}, status=status.HTTP_404_NOT_FOUND)

    # Every rejection from here shares the one uniform response.
    coupon, subtotal, rejection = validate_redeemable_coupon(code, cart)

    if rejection is not None:
        return rejection

    # Same helper and quantize parity as checkout: the preview shows the exact
    # 2-dp discount the order will store.
    discount = coupon_merchandise_discount(coupon, subtotal)

    final_total = subtotal - discount

    # Decimals stay through the math; the serializer spells 2-dp strings on the
    # wire.
    return Response(
        CouponPreviewSerializer(
            {
                "coupon": coupon.code,
                "subtotal": subtotal,
                "discount": discount,
                "final_total": final_total,
            }
        ).data
    )
