from django.contrib import admin

from common.admin import RoleAwareModelAdmin

from ..models import Refund


@admin.register(Refund)
class RefundAdmin(RoleAwareModelAdmin):
    """Read-only for finance; refunds are issued only through the shared writer."""

    capability_map = {
        "view": "refunds.create",
        "add": None,
        "change": None,
        "delete": None,
    }
    list_display = (
        "id",
        "order",
        "amount",
        "kind",
        "status",
        "gateway_refund_id",
        "actor",
        "created_at",
    )
    list_filter = ("status", "kind", "created_at")
    search_fields = (
        "id",
        "order__id",
        "order__order_number",
        "gateway_refund_id",
        "actor__username",
    )
    readonly_fields = (
        "order",
        "amount",
        "tax_amount",
        "reason",
        "kind",
        "status",
        "gateway_refund_id",
        "gateway_attempted_at",
        "reconciled_absent_at",
        "actor",
        "idempotency_key",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False  # issued by the refund seam, never hand-written

    def has_delete_permission(self, request, obj=None):
        return False  # money that moved is never deleted
