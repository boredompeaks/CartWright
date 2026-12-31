"""The view-only tax snapshot."""

from django.contrib import admin

from common.admin import RoleAwareModelAdmin

from ..models import OrderTaxLine


@admin.register(OrderTaxLine)
class OrderTaxLineAdmin(RoleAwareModelAdmin):
    """View-only: no role may add, change or delete a tax snapshot."""

    capability_map = {
        "view": "orders.read",
        "add": None,
        "change": None,
        "delete": None,
    }
    list_display = (
        "order",
        "order_item",
        "tax_kind",
        "rate",
        "tax_amount",
        "inclusive",
        "policy_code",
        "created_at",
    )
    list_filter = ("tax_kind", "inclusive", "reverse_charge")
    search_fields = ("order__order_number", "order__id", "policy_code", "hsn_code")
    readonly_fields = (
        "order",
        "order_item",
        "tax_kind",
        "jurisdiction",
        "rate",
        "taxable_base",
        "tax_amount",
        "currency",
        "inclusive",
        "reverse_charge",
        "exemption_reason",
        "tax_code",
        "hsn_code",
        "place_of_supply",
        "customer_tax_id",
        "policy_code",
        "policy_version",
        "created_at",
    )

    def has_add_permission(self, request):
        return False  # snapshots are written by checkout only

    def has_delete_permission(self, request, obj=None):
        return False  # financial history is never deletable
