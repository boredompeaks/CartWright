from django.db.models import Prefetch
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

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
    """
    prefetched = (
        Cart.objects.select_related("coupon")
        .prefetch_related(
            Prefetch(
                "items",
                queryset=CartItem.objects.select_related(
                    "product", "variant"
                ).prefetch_related("product__variants"),
            )
        )
        .get(pk=cart.pk)
    )
    return CartSerializer(prefetched).data
