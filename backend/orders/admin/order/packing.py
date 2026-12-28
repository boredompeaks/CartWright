from common.admin import RoleAwareModelAdmin

from ...state import FULFILMENT_QUEUE_STATUSES
from .inlines import OrderItemPackingInline


class PackingQueueMixin:
    """The narrowed door for staff with ``orders.fulfill`` but not ``orders.read``.

    They see the fulfilment queue with no money, account, phone or gateway
    columns, and may write only ``status``. Cancelling needs ``orders.cancel``.
    """

    scoped_view_capability = "orders.fulfill"
    scoped_queryset = FULFILMENT_QUEUE_STATUSES
    scoped_list_display = (
        "id",
        "order_number",
        "short_address",
        "city",
        "status",
        "created_at",
    )
    # Reference-only: the address is shown but must not be a customer probe.
    scoped_search_fields = ("id", "order_number")
    scoped_fieldsets = (
        (
            "Shipping",
            {"fields": ("order_number", "address", "city", "state", "pincode")},
        ),
        ("Fulfilment", {"fields": ("status",)}),
        ("Timestamps", {"fields": ("created_at", "shipped_at", "delivered_at")}),
    )
    scoped_writable_fields = frozenset({"status"})
    scoped_value_capabilities = {"status": {"cancelled": "orders.cancel"}}

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if not self.is_scoped_viewer(request):
            return queryset
        return queryset.filter(status__in=self.scoped_queryset)

    def get_list_display(self, request):
        if not self.is_scoped_viewer(request):
            return super().get_list_display(request)
        return self.scoped_list_display

    def get_search_fields(self, request):
        if not self.is_scoped_viewer(request):
            return super().get_search_fields(request)
        return self.scoped_search_fields

    def get_fieldsets(self, request, obj=None):
        if not self.is_scoped_viewer(request):
            return super().get_fieldsets(request, obj)
        return self.scoped_fieldsets

    def get_inlines(self, request, obj=None):
        if self.is_scoped_viewer(request):
            return [OrderItemPackingInline]
        return super().get_inlines(request, obj)

    # SavedFilterMixin's writes need a view permission this role lacks.
    def changelist_view(self, request, extra_context=None):
        if not self.is_scoped_viewer(request):
            return super().changelist_view(request, extra_context)
        return RoleAwareModelAdmin.changelist_view(self, request, extra_context)
