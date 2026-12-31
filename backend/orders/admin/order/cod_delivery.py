"""What the admin order writers share to settle a COD delivery made by hand."""

from django.contrib import messages
from django.db import transaction

from shipping import lifecycle as shipping_lifecycle

from .transitions import LockedOrdersMixin


class CodDeliveryMixin(LockedOrdersMixin):
    """Tell staff, lock a grid save up front and collect the cash."""

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "status":
            kwargs["help_text"] = shipping_lifecycle.COD_DELIVERY_NOTE
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "status" and field is not None:
            # The changelist grid renders no help text.
            field.widget.attrs["title"] = shipping_lifecycle.COD_DELIVERY_NOTE
        return field

    def changelist_view(self, request, extra_context=None):
        if request.method == "POST" and "_save" in request.POST:
            with transaction.atomic():
                self._lock_grid_deliveries(request)
                return super().changelist_view(request, extra_context)
        # Not wrapped: the cancel action calls carriers after its own commit.
        return super().changelist_view(request, extra_context)

    def _lock_grid_deliveries(self, request):
        """Take a grid save's locks up front, across all of its rows.

        ``save_model`` runs row by row, so a delivery would otherwise hold one
        row's products while waiting for the next row's order.
        """
        posted = {
            int(value): request.POST.get(f"{key[: -len('-id')]}-status")
            for key, value in request.POST.items()
            if key.startswith("form-") and key.endswith("-id") and value.isdecimal()
        }
        if "delivered" not in posted.values():
            return
        orders = list(self._locked_orders(self.get_queryset(request), posted))
        shipping_lifecycle.lock_for_cod_delivery(
            [order for order in orders if posted[order.pk] == "delivered"]
        )

    def _collect_cod(self, request, order):
        short = shipping_lifecycle.collect_cod_on_delivery(order, actor=request.user)
        if short:
            self.message_user(
                request,
                shipping_lifecycle.cod_stock_warning(order.pk, short),
                messages.WARNING,
            )
