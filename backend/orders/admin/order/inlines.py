"""The order's line-item inlines."""

from django.contrib import admin

from ...models import OrderItem


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    can_delete = False
    # The frozen sku/variant_name snapshots render beside the product name they
    # were taken from; the overrides below keep every column read-only, since an
    # admin edit would falsify purchase history.
    fields = (
        "product",
        "product_name",
        "sku",
        "variant_name",
        "price",
        "quantity",
        "subtotal",
        "tax_amount",
    )
    verbose_name = "Order item (snapshot)"
    verbose_name_plural = "Order items (snapshot)"

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class OrderItemPackingInline(OrderItemInline):
    """The item lines as the PACKING operator needs them.

    Packing does not hold ``orders.read``, so the per-line money is withheld.
    ``has_view_permission`` is the one thing it adds: Django skips an inline
    whose permissions are all false, and "what is in this parcel" is the point
    of the surface - it stays a read.
    """

    fields = ("product_name", "sku", "variant_name", "quantity")
    verbose_name = "Item to pack"
    verbose_name_plural = "Items to pack"

    def has_view_permission(self, request, obj=None):
        return True
