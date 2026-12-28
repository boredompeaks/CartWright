from django.contrib import admin

from ...models import OrderItem


class OrderItemInline(admin.TabularInline):
    """Read-only purchase snapshot: editing it would falsify history."""

    model = OrderItem
    extra = 0
    can_delete = False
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
    """Item lines without money, for packers who lack ``orders.read``."""

    fields = ("product_name", "sku", "variant_name", "quantity")
    verbose_name = "Item to pack"
    verbose_name_plural = "Items to pack"

    # Django skips an inline whose permissions are all false.
    def has_view_permission(self, request, obj=None):
        return True
