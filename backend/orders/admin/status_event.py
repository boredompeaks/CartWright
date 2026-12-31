"""The view-only status trail."""

from django.contrib import admin

from common.admin import RoleAwareModelAdmin

from ..models import OrderStatusEvent


@admin.register(OrderStatusEvent)
class OrderStatusEventAdmin(RoleAwareModelAdmin):
    """View-only surface for the append-only trail.

    Staff holding ``orders.read`` can read it; no role gets add/change/delete
    and even the superuser bypass is refused there. Every field renders
    read-only; the model save guard is the second immutable layer.
    """

    capability_map = {
        "view": "orders.read",
        "add": None,
        "change": None,
        "delete": None,
    }
    list_display = (
        "order",
        "from_status",
        "to_status",
        "actor",
        "trigger",
        "created_at",
    )
    list_filter = ("trigger", "to_status")
    search_fields = ("order__order_number", "order__id", "actor__username")
    readonly_fields = (
        "order",
        "from_status",
        "to_status",
        "actor",
        "trigger",
        "created_at",
    )

    def has_add_permission(self, request):
        return False  # append-only: nobody hand-writes audit rows

    def has_delete_permission(self, request, obj=None):
        return False  # audit history is never deletable
