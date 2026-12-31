"""The narrowed queue and form a packing operator gets."""

from common.admin import RoleAwareModelAdmin

from ...state import FULFILMENT_QUEUE_STATUSES
from .inlines import OrderItemPackingInline


class PackingViewMixin:
    """Scoped view for staff holding orders.fulfill only."""

    # Packing holds ``orders.fulfill`` and deliberately not ``orders.read``;
    # without this second door the operator's grid answers 200 on a URL it can
    # only guess. The scoped viewer is admitted to the FULFILMENT queue below -
    # a narrowed listing, not a wider capability, so ``export_csv`` stays
    # refused.
    scoped_view_capability = "orders.fulfill"
    # The statuses the fulfilment walk can still advance, read from orders.state
    # so the listing cannot drift from the transitions it offers.
    scoped_queryset = FULFILMENT_QUEUE_STATUSES
    # Only what packing needs: no total, discount, currency, coupon or payment
    # reference.
    scoped_list_display = (
        "id",
        "order_number",
        # Destination only: enough to sort a courier run, never a lookup key
        # (see scoped_search_fields below).
        "short_address",
        "city",
        "status",
        "created_at",
    )
    # Reference-only search: rendering the address as a destination column is
    # not authorization to search it.
    scoped_search_fields = ("id", "order_number")
    # The change form, narrowed the same way: the user, phone, money and gateway
    # columns stay out.
    scoped_fieldsets = (
        (
            "Shipping",
            {"fields": ("order_number", "address", "city", "state", "pincode")},
        ),
        ("Fulfilment", {"fields": ("status",)}),
        ("Timestamps", {"fields": ("created_at", "shipped_at", "delivered_at")}),
    )
    # What this door may WRITE: declared, not derived, and deny-by-default in
    # the base, so a scoped fieldset can never hand out a write by growing a
    # field. Fulfilment state is the one editable field; everything else is
    # read-only, so a packer cannot redirect a parcel.
    scoped_writable_fields = frozenset({"status"})
    # Cancelling is destructive authority on a financial record, gated on
    # ``orders.cancel`` which this role does not hold; named with the same
    # capability the bulk ``cancel_pending`` action answers on, so the change
    # form, the list-edit cell and the bulk action cannot drift.
    scoped_value_capabilities = {"status": {"cancelled": "orders.cancel"}}

    # Each hook narrows ONE thing for a scoped viewer and defers to Django
    # otherwise, so every other role's behaviour is byte-identical. What the
    # door may WRITE is declared above and enforced by the base.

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
            # The money half of the snapshot is withheld too; get_inlines
            # yields CLASSES, so the swap is a class substitution.
            return [OrderItemPackingInline]
        return super().get_inlines(request, obj)

    def changelist_view(self, request, extra_context=None):
        """The grid a scoped viewer lands on IS the fulfilment queue.

        ``get_queryset`` already restricts the rows, and every surface reading
        through this admin inherits that narrowing. This override only skips
        ``SavedFilterMixin``, whose write endpoints gate on a view permission
        this role deliberately lacks.
        """
        if not self.is_scoped_viewer(request):
            return super().changelist_view(request, extra_context)
        return RoleAwareModelAdmin.changelist_view(self, request, extra_context)
