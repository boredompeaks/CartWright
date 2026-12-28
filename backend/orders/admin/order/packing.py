from common.admin import RoleAwareModelAdmin

from ...state import FULFILMENT_QUEUE_STATUSES
from .inlines import OrderItemPackingInline


class PackingQueueMixin:
    """The narrowed door for staff with ``orders.fulfill`` but not ``orders.read``.

    They see the fulfilment queue with no money, account, phone or gateway
    columns, and may write only ``status``. Cancelling needs ``orders.cancel``.
    """

    # Packing holds orders.fulfill, not orders.read; without this door its grid
    # is reachable only by guessing the URL. It narrows the listing and widens
    # no capability, so export_csv stays refused.
    scoped_view_capability = "orders.fulfill"
    # From orders.state, so the queue cannot drift from the transitions it
    # offers.
    scoped_queryset = FULFILMENT_QUEUE_STATUSES
    # Only what packing needs: no money, coupon or payment reference.
    scoped_list_display = (
        "id",
        "order_number",
        # Destination only, to sort a courier run; not a search key.
        "short_address",
        "city",
        "status",
        "created_at",
    )
    # Showing the address does not authorise searching it.
    scoped_search_fields = ("id", "order_number")
    scoped_fieldsets = (
        (
            "Shipping",
            {"fields": ("order_number", "address", "city", "state", "pincode")},
        ),
        ("Fulfilment", {"fields": ("status",)}),
        ("Timestamps", {"fields": ("created_at", "shipped_at", "delivered_at")}),
    )
    # Declared, deny-by-default in the base, so a scoped fieldset cannot grant
    # a write by growing a field. A packer cannot redirect a parcel.
    scoped_writable_fields = frozenset({"status"})
    # Cancelling needs orders.cancel, the same capability as the bulk action,
    # so change form, list edit and bulk action cannot drift.
    scoped_value_capabilities = {"status": {"cancelled": "orders.cancel"}}

    # Each hook narrows one thing for a scoped viewer and otherwise defers to
    # Django, so other roles are unaffected.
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
            # The per-line money is withheld too; get_inlines yields classes.
            return [OrderItemPackingInline]
        return super().get_inlines(request, obj)

    def changelist_view(self, request, extra_context=None):
        """Scoped viewers skip SavedFilterMixin: its writes need a view
        permission this role lacks. get_queryset already narrows the rows.
        """
        if not self.is_scoped_viewer(request):
            return super().changelist_view(request, extra_context)
        return RoleAwareModelAdmin.changelist_view(self, request, extra_context)
