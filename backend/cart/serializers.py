from django.db.models import Prefetch, prefetch_related_objects
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from products.models import ProductImage
from products.serializers import ProductSerializer

from .models import Cart, CartItem


class CartItemSerializer(serializers.ModelSerializer):
    product = ProductSerializer(read_only=True)

    class Meta:
        model = CartItem
        fields = [
            "id",
            "product",
            "variant",
            "quantity",
            "created_at",
        ]


class CartSerializer(serializers.ModelSerializer):
    items = CartItemSerializer(many=True, read_only=True)

    coupon_code = serializers.SerializerMethodField()

    # The boot GET answers the empty shape with no cart row behind it, so the
    # declared contract admits nulls here; a cart-bearing response fills them.
    id = serializers.IntegerField(read_only=True, allow_null=True)
    created_at = serializers.DateTimeField(read_only=True, allow_null=True)
    updated_at = serializers.DateTimeField(read_only=True, allow_null=True)

    class Meta:
        model = Cart
        # No `session_id`: the client already owns the session cookie, and
        # echoing the raw key back only widens who can capture it.
        fields = [
            "id",
            "items",
            "coupon_code",
            "created_at",
            "updated_at",
        ]

    @extend_schema_field({"type": "string", "nullable": True})
    def get_coupon_code(self, obj):
        # A method field keeps the nullable FK traversal explicit instead of
        # relying on DRF's source-chain None handling.
        return obj.coupon.code if obj.coupon_id else None


def serialize_cart(cart):
    """The cart response body with its whole graph preloaded.

    The nested shape is items -> product -> variants, and ProductSerializer
    reads the variant list several times per product; unpreloaded that is one
    product query and eight variant queries per line. Prefetching makes the
    serialization cost flat in the number of items.

    ``cart`` is None for a caller that owns no cart yet: the boot GET answers
    the same shape with no id rather than minting a session and cart row.
    """
    if cart is None:
        return {
            "id": None,
            "items": [],
            "coupon_code": None,
            "created_at": None,
            "updated_at": None,
        }
    # task: PR361 -- prefetch on the cart the caller already loaded instead of
    # re-reading it: an empty cart must stay at session + cart + items, and a
    # cart deleted concurrently must serialize in memory, not raise.
    prefetch_related_objects(
        [cart],
        Prefetch(
            "items",
            # The join groups rows by product, so pin the line order: line
            # order is id order (CartItem.Meta.ordering), the documented
            # contract. A row relocated by a non-HOT UPDATE keeps its id
            # position; the old heap order moved it to the end.
            queryset=CartItem.objects.select_related("product")
            .prefetch_related(
                "product__variants",
                Prefetch(
                    "product__images",
                    queryset=ProductImage.objects.order_by("position", "id"),
                ),
            )
            .order_by("id"),
        ),
    )
    return CartSerializer(cart).data
