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

from config.openapi import ERROR_ENVELOPE_REF
from orders._deadlock import map_deadlock_exhaustion, with_deadlock_retries
from orders.views.checkout import validate_redeemable_coupon
from products.models import Product, ProductVariant

from .models import Cart, CartItem
from .serializers import CartSerializer, serialize_cart
from .services import issue_guest_id, resolve_cart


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
    """The uniform 404 for a variant checkout would refuse on this line.

    task: PR174-delta2
    A re-add or quantity-only PATCH keeps the line's variant, so one retired
    after the add must be refused here exactly as checkout refuses it
    (``_cart_line_variant_unavailable``) instead of reporting success.
    """
    if variant is None:
        return None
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


def _object_body(data):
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


def _adopt_locked_line(lines, cart_item, product, variant, quantity):
    """Adopt an explicit variant onto a locked legacy line, exactly once.

    Returns the stock refusal Response or whether the line was adopted. The
    increment is F() under the row lock, so a deadlock retry re-reads the row
    and never replays a stale quantity.
    """
    with transaction.atomic():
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
            cart_item.quantity = locked.quantity + quantity
            cart_item.variant = variant
        return adopted


def _create_cart_line(cart, product, variant, quantity):
    """Insert one cart line in its own retried transaction."""
    with transaction.atomic():
        return CartItem.objects.create(
            cart=cart, product=product, variant=variant, quantity=quantity
        )


def _merge_locked_line(cart_item, product, variant, explicit_variant, quantity):
    """One locked merge attempt: an outcome marker or a refusal Response."""
    with transaction.atomic():
        locked = CartItem.objects.select_for_update().filter(pk=cart_item.pk).first()
        if locked is None:
            cart_item.save()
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


def _save_cart_line(cart_item):
    """Persist the view's absolute line state in its own retried transaction."""
    with transaction.atomic():
        cart_item.save()


def _delete_cart_line(cart_item):
    """Delete one line in its own retried transaction."""
    with transaction.atomic():
        cart_item.delete()


def _clear_coupon(cart_pk):
    """Remove the applied coupon under the cart lock; returns the cart body."""
    with transaction.atomic():
        locked = Cart.objects.select_for_update().get(pk=cart_pk)
        if locked.coupon_id:
            locked.coupon = None
            locked.save(update_fields=["coupon"])
        # PR361: prefetch the response graph before serializing, like every
        # other cart response path.
        return serialize_cart(locked)


def _apply_coupon(cart_pk, coupon):
    """Store the validated coupon under the cart lock; returns the cart body."""
    with transaction.atomic():
        locked = Cart.objects.select_for_update().get(pk=cart_pk)
        locked.coupon = coupon
        locked.save(update_fields=["coupon"])
        # PR361: prefetch the response graph before serializing, like every
        # other cart response path.
        return serialize_cart(locked)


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

    # Ownership lives in one place: a signed-in caller gets the account cart, a
    # guest the session cart. A GET is the SPA's boot call and must not mint
    # either row: no session or cart exists until the first mutation.
    if request.method == "GET":
        response = Response(serialize_cart(resolve_cart(request, create=False)))
        issue_guest_id(request, response)
        return response

    cart = resolve_cart(request)

    if request.method == "POST":
        body = _object_body(request.data)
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

        # #108/#130 slice E: the line may name a variant; an omitted one
        # resolves to the sole active variant. Unknown/foreign/retired
        # variants answer the uniform product 404.
        variant_id = body.get("variant_id")
        explicit_variant = variant_id not in (None, "")
        variant, refusal = _resolve_cart_variant(product, variant_id)
        if refusal is not None:
            return refusal

        # Advisory only: the summed re-check at payment time is the authority.
        if quantity > _cart_available(product, variant):
            return Response(
                {"error": "Not enough stock"}, status=status.HTTP_400_BAD_REQUEST
            )

        # One line per (product, variant): an exact variant merges into its
        # line, a legacy line adopts an explicit variant, and a
        # variant-less re-add merges into its legacy line or the sole
        # existing line; any other variant mints its own line.
        lines = CartItem.objects.filter(cart=cart, product=product)
        cart_item = None
        quantity_applied = False  # PR198-delta2: adoption already added qty.
        if explicit_variant:
            cart_item = lines.filter(variant=variant).first()
            if cart_item is None:
                cart_item = lines.filter(variant__isnull=True).first()
            if cart_item is not None and cart_item.variant_id is None:
                if cart_item.quantity + quantity > _cart_available(product, variant):
                    return Response(
                        {"error": "Not enough stock"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                # PR198-delta3: locked qty gates F() (+delta2 one UPDATE, no torn read).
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
        else:
            cart_item = lines.filter(variant__isnull=True).first()
            if cart_item is None and lines.count() == 1:
                cart_item = lines.first()
            if cart_item is None and lines.exists():
                return Response(
                    {"error": "variant_id is required"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        created = cart_item is None
        if created:
            try:
                cart_item = with_deadlock_retries(
                    _create_cart_line, cart, product, variant, quantity
                )
            except IntegrityError:
                created = False
                cart_item = CartItem.objects.get(
                    cart=cart, product=product, variant=variant
                )

        if not created:
            gate_variant = variant if explicit_variant else cart_item.variant
            refusal = _line_variant_unavailable(product, gate_variant)
            if refusal is not None:
                return refusal
            # PR198-delta3: adoption already folded qty into the locked row.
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
                # PR198-delta4: locked row alone gates/merges; a retargeted
                # explicit line falls through to create/refetch below.
                while True:
                    outcome = with_deadlock_retries(
                        _merge_locked_line,
                        cart_item,
                        product,
                        variant,
                        explicit_variant,
                        quantity,
                    )
                    if outcome in (_MERGE_APPLIED, _MERGE_MISSING):
                        break
                    if isinstance(outcome, Response):
                        return outcome
                    refusal = _line_variant_unavailable(product, variant)
                    if refusal is not None:
                        return refusal
                    try:
                        with_deadlock_retries(
                            _create_cart_line, cart, product, variant, quantity
                        )
                    except IntegrityError:
                        cart_item = CartItem.objects.get(
                            cart=cart, product=product, variant=variant
                        )
                        cart_item.quantity += quantity
                    else:
                        break

        return Response(serialize_cart(cart), status=status.HTTP_201_CREATED)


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
        cart_item = CartItem.objects.get(id=item_id, cart=cart)

    except CartItem.DoesNotExist:
        return Response(
            {"error": "Cart item not found"}, status=status.HTTP_404_NOT_FOUND
        )

    if request.method == "PATCH":
        body = _object_body(request.data)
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

        # #108/#130 slice E: a PATCH may re-target the line at another
        # variant of the same product (validated exactly like the add
        # path); an absent or blank key keeps the line's current variant.
        # Blank (""/None) names no variant, exactly as POST treats it
        # (its ``explicit_variant`` check): only a named variant
        # re-targets, so a blank never silently clears attribution to a
        # legacy line.
        if body.get("variant_id") not in (None, ""):
            variant, refusal = _resolve_cart_variant(
                cart_item.product, body.get("variant_id")
            )
            if refusal is not None:
                return refusal
        else:
            variant = cart_item.variant

        refusal = _line_variant_unavailable(cart_item.product, variant)
        if refusal is not None:
            return refusal

        if (
            CartItem.objects.filter(
                cart=cart, product=cart_item.product, variant=variant
            )
            .exclude(pk=cart_item.pk)
            .exists()
        ):
            return Response(
                {"error": "Product already in cart with a different variant"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Advisory like the add path: payment's summed re-check is the authority.
        if quantity > _cart_available(cart_item.product, variant):
            return Response(
                {"error": "Not enough stock"}, status=status.HTTP_400_BAD_REQUEST
            )

        cart_item.quantity = quantity
        cart_item.variant = variant
        try:  # PR198-delta1: a lost retarget race reads as the sequential 400 above.
            with_deadlock_retries(_save_cart_line, cart_item)
        except IntegrityError:
            return Response(
                {"error": "Product already in cart with a different variant"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(serialize_cart(cart_item.cart))

    elif request.method == "DELETE":
        cart = cart_item.cart

        with_deadlock_retries(_delete_cart_line, cart_item)

        return Response(serialize_cart(cart), status=status.HTTP_200_OK)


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
    """Apply/remove a coupon as persistent cart state.

    The coupon rides the Cart as a FK, so it survives across requests; checkout
    re-validates it, so a coupon invalidated between apply and checkout can never
    reach an order.
    """

    cart = resolve_cart(request, create=False)

    if cart is None:
        return Response({"error": "Cart not found"}, status=status.HTTP_404_NOT_FOUND)

    if request.method == "DELETE":
        # Idempotent by contract: removing with no coupon applied still succeeds
        # and returns the cart body so the client can re-render without a GET.
        data = with_deadlock_retries(_clear_coupon, cart.pk)

        return Response(data)

    code = _object_body(request.data).get("code")

    if not code:
        return Response(
            {"error": "Coupon code is required"}, status=status.HTTP_400_BAD_REQUEST
        )

    # Same gate as the public preview: an unknown/inactive/expired/limit-hit/
    # below-minimum coupon is refused with the same uniform body and never stored.
    coupon, _subtotal, rejection = validate_redeemable_coupon(code, cart)

    if rejection is not None:
        return rejection

    # Lock the cart row around the write: this serializes a concurrent
    # apply/remove pair (double submit) on the cart.
    data = with_deadlock_retries(_apply_coupon, cart.pk, coupon)

    return Response(data, status=status.HTTP_200_OK)
