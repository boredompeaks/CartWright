"""Orders the GST sweep could not document."""

from django.contrib import admin

from common.admin import RoleAwareModelAdmin

from ..models import DocumentRefusal


@admin.register(DocumentRefusal)
class DocumentRefusalAdmin(RoleAwareModelAdmin):
    """Orders the GST sweep could not document; rows clear once it can."""

    capability_map = {"view": "orders.read"}
    list_display = ("order", "kind", "reason", "attempted_at")
    list_filter = ("kind",)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .exclude(kind=DocumentRefusal.Kind.INVOICE, order__invoice__isnull=False)
        )

    def has_add_permission(self, request):
        return False
