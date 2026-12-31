from django.db import IntegrityError, transaction
from django.db.models import F
from django.views.decorators.csrf import ensure_csrf_cookie
from drf_spectacular.utils import (
    extend_schema,
    extend_schema_view,
    inline_serializer,
)
from rest_framework import serializers, status
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
    throttle_scope,
)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from cart import api_docs
from config.openapi import ERROR_ENVELOPE_REF
from orders._deadlock import map_deadlock_exhaustion, with_deadlock_retries
from orders.checkout.coupons import validate_redeemable_coupon
from products.models import Product, ProductVariant

from .models import CartItem
from .serializers import CartSerializer, serialize_cart
from .services import (
    cap_claims,
    complete_pending_merges,
    issue_guest_id,
    lock_cart,
    release_claims,
    release_other_variant_claims,
    resolve_cart,
)


class CartMutationRateThrottle(ScopedRateThrottle):
    """Applies the 'cart' scope to mutating methods only.

    Reads must not consume the budget that guards write abuse, so safe methods
    bypass the throttle.
    """

    def allow_request(self, request, view):
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return True
        return super().allow_request(request, view)


def _product_not_found():
    """The one uniform 404: unknown, delisted, foreign or retired all read alike."""
    return Response({"error": "Product not found"}, status=status.HTTP_404_NOT_FOUND)


def _resolve_cart_variant(product, variant_id):
    """The variant a cart line buys, or ``(None, refusal)``.

    #108/#130 slice E, mirroring checkout's ``_cart_line_variant_unavailable``:
    a named variant must exist, belong to this product and be active —
    missing/foreign/retired all answer the uniform product 404. An
    omitted variant stores NO variant (a legacy line): checkout resolves
    it to the sole active variant when one exists and refuses it
    otherwise, which keeps a legacy cart's identity legacy until then.
    """
    if variant_id is None or variant_id == "":
        return None, None
    try:
        variant = ProductVariant.objects.get(id=variant_id)
    except (ProductVariant.DoesNotExist, ValueError, TypeError):
        return None, _product_not_found()
    if variant.product_id != product.id or not variant.is_active:
        return None, _product_not_found()
    return variant, None


def _line_variant_unavailable(product, variant):
    """The uniform 404 for a line checkout would refuse for want of a variant.

    A re-add or quantity-only PATCH keeps the line's variant, so one retired
    after the add must be refused here exactly as checkout refuses it
    (``_cart_line_variant_unavailable``) instead of reporting success.
    """
    if variant is None:
        if product.variants.filter(is_active=True).exists():
            return None
        return _product_not_found()
    if variant.product_id != product.id or not variant.is_active:
        return _product_not_found()
    return None


def _cart_available(product, variant):
    """Advisory on-hand for a cart gate, per bought variant.

    A variant line gates on that variant's own stock — never the
    product aggregate, so a stocked sibling cannot wave a sold-out
    variant into the cart. Live holds and ``safety_stock`` stay out:
    the cart gate is advisory raw on-hand exactly as pre-flip, and the
    checkout lock enforces canonical ATS (net of holds and safety).
    """
    if variant is not None:
        return variant.stock
    return product.sellable_stock()


def object_body(data):
    """The write body as a dict, or ``{}`` when it is not a JSON object.

    A list/scalar/null body parses fine but has no ``.get``, so reading keys off
    it 500s; as ``{}`` it falls into the endpoint's own missing-key 400 instead.
    """
    return data if isinstance(data, dict) else {}


# This GET is the SPA's boot call (the header cart badge runs it on page load),
# so it issues the csrftoken cookie before the first gated mutation; enforcement
# itself lives in common.authentication.SessionCartCSRFAuthentication.
_CART_ADD_REQUEST = inline_serializer(
    name="CartAddRequest",
    fields={
        "product_id": serializers.IntegerField(),
        "quantity": serializers.IntegerField(required=False, min_value=1),
        "variant_id": serializers.IntegerField(required=False, allow_null=True),
    },
)
_CART_ITEM_PATCH_REQUEST = inline_serializer(
    name="CartItemPatchRequest",
    fields={
        "quantity": serializers.IntegerField(min_value=1),
        "variant_id": serializers.IntegerField(required=False, allow_null=True),
    },
)
_CART_COUPON_REQUEST = inline_serializer(
    name="CartCouponRequest",
    fields={
        "code": serializers.CharField(),
    },
)

# Outcomes of one locked merge attempt (cart add).
_MERGE_MISSING = "missing"
_MERGE_RETARGET = "retarget"
_MERGE_APPLIED = "applied"


def _matching_line(lines, variant):
    """The line an add of ``variant`` folds into, if any.

    A named variant takes its own line, else the legacy one; an unnamed add
    takes the legacy line, else the sole line.
    """
    if variant is not None:
        return (
            lines.filter(variant=variant).first()
            or lines.filter(variant__isnull=True).first()
        )
    candidates = list(lines)
    for line in candidates:
        if line.variant_id is None:
            return line
    return candidates[0] if len(candidates) == 1 else None


def _adopt_locked_line(lines, cart_item, product, variant, quantity):
    """Adopt an explicit variant onto a locked legacy line, exactly once.

    Returns the stock refusal Response or whether the line was adopted. The
    increment is F() under the row lock, so a deadlock retry re-reads the row
    and never replays a stale quantity.
    """
    with transaction.atomic():
        lock_cart(cart_item.cart)
        locked = (
            lines.select_for_update()
            .filter(pk=cart_item.pk, variant__isnull=True)
            .first()
        )
        if locked is not None and locked.quantity + quantity > _cart_available(
            product, variant
        ):
            return Response(
                {"error": "Not enough stock"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        adopted = locked is not None and bool(
            lines.filter(pk=locked.pk, variant__isnull=True).update(
                variant=variant, quantity=F("quantity") + quantity
            )
        )
        if adopted:
            release_other_variant_claims(locked.pk, variant)
            cart_item.quantity = locked.quantity + quantity
            cart_item.variant = variant
        return adopted


def _create_cart_line(cart, product, variant, quantity):
    """Add under the cart lock; returns a refusal Response or None.

    The caller's lookup was unlocked, so a line that appeared since (another
    add, the sign-in merge) is folded into instead of duplicated.
    """
    with transaction.atomic():
        lock_cart(cart)
        lines = cart.items.filter(product=product)
        # Sale cleanup writes without the cart lock: lock the match or miss it.
        line = _matching_line(lines.select_for_update(), variant)
        if line is None:
            if variant is None and lines.exists():
                return Response(
                    {"error": "variant_id is required"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            CartItem.objects.create(
                cart=cart, product=product, variant=variant, quantity=quantity
            )
            return None
        if variant is not None and line.variant_id is None:
            outcome = _adopt_locked_line(lines, line, product, variant, quantity)
        else:
            outcome = _merge_locked_line(
                line, product, variant, variant is not None, quantity
            )
        return outcome if isinstance(outcome, Response) else None


def _merge_locked_line(cart_item, product, variant, explicit_variant, quantity):
    """One locked merge attempt: an outcome marker or a refusal Response."""
    with transaction.atomic():
        lock_cart(cart_item.cart)
        locked = CartItem.objects.select_for_update().filter(pk=cart_item.pk).first()
        if locked is None:
            return _MERGE_MISSING
        if explicit_variant and locked.variant_id != variant.id:
            return _MERGE_RETARGET
        locked_variant = locked.variant
        refusal = _line_variant_unavailable(product, locked_variant)
        if refusal is not None:
            return refusal
        if locked.quantity + quantity > _cart_available(product, locked_variant):
            return Response(
                {"error": "Not enough stock"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        CartItem.objects.filter(pk=locked.pk).update(quantity=F("quantity") + quantity)
        return _MERGE_APPLIED


def _save_cart_line(cart_item, named_variant, quantity):
    """Gate and write one edit under the cart lock; a refusal Response or None.

    The line is re-read: the sign-in merge or a removal may have changed it
    while this request waited, and an unnamed variant keeps the current one.
    """
    with transaction.atomic():
        cart = lock_cart(cart_item.cart)
        line = cart.items.select_for_update().filter(pk=cart_item.pk).first()
        if line is None:
            return Response(
                {"error": "Cart item not found"}, status=status.HTTP_404_NOT_FOUND
            )
        product = cart_item.product
        variant = named_variant or line.variant

        refusal = _line_variant_unavailable(product, variant)
        if refusal is not None:
            return refusal

        others = cart.items.filter(product=product, variant=variant)
        if others.exclude(pk=line.pk).exists():
            return Response(
                {"error": "Product already in cart with a different variant"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Advisory like the add path: payment's summed re-check is the authority.
        if quantity > _cart_available(product, variant):
            return Response(
                {"error": "Not enough stock"}, status=status.HTTP_400_BAD_REQUEST
            )

        if line.variant_id not in (None, getattr(variant, "pk", None)):
            release_claims(line.pk)
        else:
            if quantity < line.quantity:
                cap_claims(line.pk, quantity)
            if line.variant_id is None and variant is not None:
                release_other_variant_claims(line.pk, variant)

        line.quantity = quantity
        line.variant = variant
        line.save(update_fields=["quantity", "variant"])
        return None


def _delete_cart_line(cart_item):
    """Delete one line in its own retried transaction."""
    with transaction.atomic():
        lock_cart(cart_item.cart)
        cart_item.delete()


def _clear_coupon(cart):
    """Remove the applied coupon under the cart lock; returns the cart body."""
    with transaction.atomic():
        locked = lock_cart(cart)
        if locked.coupon_id:
            locked.coupon = None
            locked.save(update_fields=["coupon"])
        return serialize_cart(locked)


def _apply_coupon(cart, coupon):
    """Store the validated coupon under the cart lock; returns the cart body."""
    with transaction.atomic():
        locked = lock_cart(cart)
        locked.coupon = coupon
        locked.save(update_fields=["coupon"])
        return serialize_cart(locked)


@extend_schema_view(
    get=api_docs.retrieve,
    post=api_docs.add_item,
)
@extend_schema_view(
    get=extend_schema(responses={200: CartSerializer}),
    post=extend_schema(
        request=_CART_ADD_REQUEST,
        responses={
            201: CartSerializer,
            400: ERROR_ENVELOPE_REF,
            404: ERROR_ENVELOPE_REF,
        },
    ),
)
@api_view(["GET", "POST"])
# Public: the guest cart is session-scoped, not account-scoped.
@permission_classes([AllowAny])
@ensure_csrf_cookie
@throttle_classes([CartMutationRateThrottle])
@throttle_scope("cart")
@map_deadlock_exhaustion
def cart_detail(request):

    if request.user.is_authenticated:
        complete_pending_merges(request.user)

    # The boot GET must not mint a session or cart row.
    if request.method == "GET":
        response = Response(serialize_cart(resolve_cart(request, create=False)))
        issue_guest_id(request, response)
        return response

    cart = resolve_cart(request)

    if request.method == "POST":
        body = object_body(request.data)
        product_id = body.get("product_id")
        quantity = body.get("quantity", 1)

        if not product_id:
            return Response(
                {"error": "product_id is required"}, status=status.HTTP_400_BAD_REQUEST
            )

        try:
            product = Product.objects.get(id=product_id)

        except (Product.DoesNotExist, ValueError, TypeError):
            # ValueError/TypeError: non-numeric product_id must 404, not 500
            return Response(
                {"error": "Product not found"}, status=status.HTTP_404_NOT_FOUND
            )

        # A delisted product is answered exactly like an unknown one — same 404,
        # same body — so cart add is not an oracle distinguishing "never existed"
        # from "taken off sale".
        if not product.is_active:
            return Response(
                {"error": "Product not found"}, status=status.HTTP_404_NOT_FOUND
            )

        try:
            quantity = int(quantity)

        except (ValueError, TypeError):
            return Response(
                {"error": "Quantity must be a number"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if quantity <= 0:
            return Response(
                {"error": "Quantity must be greater than 0"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Unknown, foreign and retired variants answer the uniform product 404.
        variant_id = body.get("variant_id")
        explicit_variant = variant_id not in (None, "")
        variant, refusal = _resolve_cart_variant(product, variant_id)
        if refusal is not None:
            return refusal
        refusal = _line_variant_unavailable(product, variant)
        if refusal is not None:
            return refusal

        # Advisory only: the summed re-check at payment time is the authority.
        if quantity > _cart_available(product, variant):
            return Response(
                {"error": "Not enough stock"}, status=status.HTTP_400_BAD_REQUEST
            )

        # The related manager caches ``cart`` on each line for the writers' lock.
        lines = cart.items.filter(product=product)
        cart_item = _matching_line(lines, variant)
        quantity_applied = False  # Adoption already added the quantity.
        if explicit_variant and cart_item is not None and cart_item.variant_id is None:
            if cart_item.quantity + quantity > _cart_available(product, variant):
                return Response(
                    {"error": "Not enough stock"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                adopted = with_deadlock_retries(
                    _adopt_locked_line,
                    lines,
                    cart_item,
                    product,
                    variant,
                    quantity,
                )
            except IntegrityError:
                adopted = False
            if isinstance(adopted, Response):
                return adopted
            if not adopted:
                cart_item = None
            else:
                quantity_applied = True

        if cart_item is None:
            refusal = with_deadlock_retries(
                _create_cart_line, cart, product, variant, quantity
            )
            if refusal is not None:
                return refusal
        else:
            gate_variant = variant if explicit_variant else cart_item.variant
            refusal = _line_variant_unavailable(product, gate_variant)
            if refusal is not None:
                return refusal
            new_quantity = (
                cart_item.quantity
                if quantity_applied
                else cart_item.quantity + quantity
            )

            if new_quantity > _cart_available(product, gate_variant):
                return Response(
                    {"error": "Not enough stock"}, status=status.HTTP_400_BAD_REQUEST
                )

            cart_item.quantity = new_quantity
            if explicit_variant:
                cart_item.variant = variant
            if not quantity_applied:
                outcome = with_deadlock_retries(
                    _merge_locked_line,
                    cart_item,
                    product,
                    variant,
                    explicit_variant,
                    quantity,
                )
                if isinstance(outcome, Response):
                    return outcome
                if outcome in (_MERGE_RETARGET, _MERGE_MISSING):
                    # The line moved or was removed: add afresh under the lock.
                    refusal = _line_variant_unavailable(
                        product, variant
                    ) or with_deadlock_retries(
                        _create_cart_line, cart, product, variant, quantity
                    )
                    if refusal is not None:
                        return refusal

        return Response(serialize_cart(cart), status=status.HTTP_201_CREATED)


@extend_schema_view(
    patch=api_docs.update_item,
    delete=api_docs.remove_item,
)
@extend_schema_view(
    patch=extend_schema(
        request=_CART_ITEM_PATCH_REQUEST,
        responses={
            200: CartSerializer,
            400: ERROR_ENVELOPE_REF,
            404: ERROR_ENVELOPE_REF,
        },
    ),
    delete=extend_schema(responses={200: CartSerializer, 404: ERROR_ENVELOPE_REF}),
)
@api_view(["PATCH", "DELETE"])
# Public: the guest cart is session-scoped, not account-scoped.
@permission_classes([AllowAny])
@throttle_scope("cart")
@map_deadlock_exhaustion
def cart_item_detail(request, item_id):

    # Uniform 404 (no existence leaks): no cart for this caller answers exactly
    # like a missing item, and lookup is scoped to the caller's own cart.
    cart = resolve_cart(request, create=False)

    if cart is None:
        return Response({"error": "Cart not found"}, status=status.HTTP_404_NOT_FOUND)

    try:
        cart_item = cart.items.get(id=item_id)

    except CartItem.DoesNotExist:
        return Response(
            {"error": "Cart item not found"}, status=status.HTTP_404_NOT_FOUND
        )

    if request.method == "PATCH":
        body = object_body(request.data)
        quantity = body.get("quantity")

        if quantity is None:
            return Response(
                {"error": "quantity is required"}, status=status.HTTP_400_BAD_REQUEST
            )

        try:
            quantity = int(quantity)

        except (ValueError, TypeError):
            return Response(
                {"error": "Quantity must be a number"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if quantity <= 0:
            return Response(
                {"error": "Quantity must be greater than 0"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Only a named variant re-targets; a blank never clears the attribution.
        variant = None
        if body.get("variant_id") not in (None, ""):
            variant, refusal = _resolve_cart_variant(
                cart_item.product, body.get("variant_id")
            )
            if refusal is not None:
                return refusal

        try:  # A lost retarget race reads as a duplicate line.
            refusal = with_deadlock_retries(
                _save_cart_line, cart_item, variant, quantity
            )
        except IntegrityError:
            return Response(
                {"error": "Product already in cart with a different variant"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if refusal is not None:
            return refusal

        return Response(serialize_cart(cart))

    elif request.method == "DELETE":
        with_deadlock_retries(_delete_cart_line, cart_item)

        return Response(serialize_cart(cart), status=status.HTTP_200_OK)


@extend_schema_view(
    post=api_docs.apply_coupon,
    delete=api_docs.remove_coupon,
)
@extend_schema_view(
    post=extend_schema(
        request=_CART_COUPON_REQUEST,
        responses={
            200: CartSerializer,
            400: ERROR_ENVELOPE_REF,
            404: ERROR_ENVELOPE_REF,
        },
    ),
    delete=extend_schema(responses={200: CartSerializer, 404: ERROR_ENVELOPE_REF}),
)
@api_view(["POST", "DELETE"])
# Public: the coupon rides the session cart a guest owns.
@permission_classes([AllowAny])
@throttle_scope("cart")
@map_deadlock_exhaustion
def cart_coupon(request):
    # Checkout re-validates the coupon, so one invalidated after apply never
    # reaches an order.

    cart = resolve_cart(request, create=False)

    if cart is None:
        return Response({"error": "Cart not found"}, status=status.HTTP_404_NOT_FOUND)

    if request.method == "DELETE":
        # Idempotent by contract: removing with no coupon applied still succeeds
        # and returns the cart body so the client can re-render without a GET.
        data = with_deadlock_retries(_clear_coupon, cart)

        return Response(data)

    code = object_body(request.data).get("code")

    if not code:
        return Response(
            {"error": "Coupon code is required"}, status=status.HTTP_400_BAD_REQUEST
        )

    # Same gate as the public preview: an unknown/inactive/expired/limit-hit/
    # below-minimum coupon is refused with the same uniform body and never stored.
    coupon, _subtotal, rejection = validate_redeemable_coupon(code, cart)

    if rejection is not None:
        return rejection

    data = with_deadlock_retries(_apply_coupon, cart, coupon)

    return Response(data, status=status.HTTP_200_OK)
