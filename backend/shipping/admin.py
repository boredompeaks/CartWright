"""RBAC admin seam for shipping methods/rates and for shipments.

Rate management follows the money (``shipping.manage``), while shipment data
needs ``shipments.read``/``shipments.write``; neither admin declares
``scoped_view_capability``, so the packing operator gets no second door.
"""

from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Count

from common.admin import RoleAwareModelAdmin

from .lifecycle import (
    COD_DELIVERY_NOTE,
    ORDER_DELIVERED,
    cod_delivery_refusal,
    cod_parcel_was_parked,
    cod_stock_warning,
    collect_cod_for_delivered_order,
    collect_cod_for_parcel,
    returned_parcel_refusal,
    sync_order_status,
)
from .models import (
    Shipment,
    ShipmentEvent,
    ShippingMethod,
    ShippingProvider,
    ShippingRate,
)

SHIPPING_MANAGE = "shipping.manage"
SHIPMENT_READ = "shipments.read"
SHIPMENT_WRITE = "shipments.write"

SHIPPING_CAPABILITY_MAP = {
    "view": SHIPPING_MANAGE,
    "add": SHIPPING_MANAGE,
    "change": SHIPPING_MANAGE,
    "delete": SHIPPING_MANAGE,
}

SHIPMENT_CAPABILITY_MAP = {
    "view": SHIPMENT_READ,
    "add": SHIPMENT_WRITE,
    "change": SHIPMENT_WRITE,
    "delete": SHIPMENT_WRITE,
}

# Shown beside the order select on the add form; the change form is read-only.
SHIPMENT_ORDER_HELP_TEXT = (
    "A parcel belongs to the order it was created for. To serve another "
    "order, create a new parcel."
)


@admin.register(ShippingMethod)
class ShippingMethodAdmin(RoleAwareModelAdmin):
    capability_map = SHIPPING_CAPABILITY_MAP
    list_display = ("code", "name", "is_active", "rate_count", "updated_at")
    list_filter = ("is_active",)
    search_fields = ("code", "name")
    ordering = ("code",)

    @admin.display(description="Rates")
    def rate_count(self, obj):
        return obj._rate_count

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_rate_count=Count("rates"))


class _AlwaysAppliedRelatedFilter(admin.RelatedFieldListFilter):
    def has_output(self):
        # Django drops a one-choice filter, and with it a value in the address.
        return bool(self.used_parameters) or super().has_output()


@admin.register(ShippingRate)
class ShippingRateAdmin(RoleAwareModelAdmin):
    capability_map = SHIPPING_CAPABILITY_MAP
    list_display = (
        "method",
        "amount",
        "region",
        "postal_code_prefix",
        "is_active",
    )
    list_filter = ("is_active", ("method", _AlwaysAppliedRelatedFilter))
    # Autocomplete, not a raw id box: method codes are the client-facing
    # identifiers, so typing an id would mint a method nobody can order.
    autocomplete_fields = ("method",)
    search_fields = ("region", "postal_code_prefix")
    ordering = ("method__code", "amount")


class ShipmentAdminForm(forms.ModelForm):
    def clean(self):
        cleaned = super().clean()
        if (
            cleaned.get("status") != Shipment.Status.DELIVERED
            or "status" not in self.changed_data
        ):
            return cleaned
        # ``order`` is a form field on the add form only.
        if self.instance.pk is None:
            order = cleaned.get("order")
            refusal = cod_delivery_refusal(order) if order else None
        else:
            # Held to commit (the admin view is atomic), ahead of the save.
            parcel = Shipment.objects.select_for_update().get(pk=self.instance.pk)
            refusal = returned_parcel_refusal(parcel) or cod_delivery_refusal(
                self.instance.order
            )
        if refusal:
            self.add_error("status", refusal)
        return cleaned


@admin.register(Shipment)
class ShipmentAdmin(RoleAwareModelAdmin):
    """The ``/admin/shipments`` surface.

    ``order`` and ``provider`` are plain selects by design: the order admin's
    search lacks ``order_number``, and provider autocomplete would 403 the
    support role that holds ``shipments.write`` but not ``shipping.manage``.
    ``order`` is bound once (add-only) so a parcel's trail cannot be re-pointed.
    """

    capability_map = SHIPMENT_CAPABILITY_MAP
    form = ShipmentAdminForm
    list_select_related = ("order__user", "provider")
    list_display = (
        "order",
        "tracking_number",
        "carrier",
        "provider",
        "status",
        "estimated_delivery",
        "updated_at",
    )
    list_filter = ("status", "carrier", "provider")
    search_fields = (
        "tracking_number",
        "carrier",
        "provider__code",
        "provider__name",
        "order__order_number",
    )
    # Adapter-written booking facts are read-only here: staff move status and
    # notes, the carrier seam owns AWB/label/cost facts.
    readonly_fields = (
        "provider_order_id",
        "label_url",
        "cod_amount",
        "actual_cost",
        "created_at",
        "updated_at",
    )
    date_hierarchy = "created_at"

    def get_readonly_fields(self, request, obj=None):
        """Bind the parcel to its order after creation.

        Django's ``get_form`` drops read-only fields from the ModelForm, so a
        posted ``order`` on the change form cannot re-point an existing parcel.
        """
        readonly = super().get_readonly_fields(request, obj)
        if obj is not None:
            readonly += ("order",)
        return readonly

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "status":
            kwargs["help_text"] = COD_DELIVERY_NOTE
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "order":
            kwargs["help_text"] = SHIPMENT_ORDER_HELP_TEXT
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_form(self, request, obj=None, change=False, **kwargs):
        """Offer only active providers, plus this parcel's own if retired.

        ``is_active`` is the provider retirement switch (the FK is PROTECT):
        a retired row must not be newly selectable, but a parcel already
        filed under it keeps its provider editable instead of being forced
        to re-point. Adapter booking already requires an active row.
        """
        form = super().get_form(request, obj=obj, change=change, **kwargs)
        provider_field = form.base_fields.get("provider")
        if provider_field is not None:
            providers = ShippingProvider.objects.filter(is_active=True)
            if obj is not None and obj.provider_id:
                providers = providers | ShippingProvider.objects.filter(
                    pk=obj.provider_id
                )
            provider_field.queryset = providers
        return form

    def save_model(self, request, obj, form, change):
        """Append the tracking event for this save, in the same transaction.

        ``old`` is read under ``select_for_update()`` so concurrent operators
        cannot record the same ``from_status``; an unchanged status writes no
        event, and the linked order's move runs in the same transaction with a
        refusal surfaced as a warning rather than a failed save.
        """
        with transaction.atomic():
            old = None
            if change:
                old = Shipment.objects.select_for_update().get(pk=obj.pk).status
            super().save_model(request, obj, form, change)
            if old != obj.status:
                ShipmentEvent.objects.create(
                    shipment=obj,
                    from_status=old,
                    to_status=obj.status,
                    actor=request.user,
                )
            delivering = old != obj.status and obj.status == Shipment.Status.DELIVERED
            short = (
                collect_cod_for_parcel(obj, actor=request.user) if delivering else []
            )
            result = sync_order_status(obj, actor=request.user)
            if delivering and result.moved_to == ORDER_DELIVERED:
                # The last parcel of an order delivers the order itself.
                short += collect_cod_for_delivered_order(
                    obj.order_id, actor=request.user
                )
            if delivering and cod_parcel_was_parked(obj):
                self.message_user(
                    request,
                    f"Order #{obj.order_id}: cash not recorded, because the order "
                    "has more than one cash-on-delivery parcel. Once it is all "
                    "paid, mark the order itself delivered; if it already is, "
                    "account for the cash outside the store.",
                    level=messages.WARNING,
                )
            if short:
                self.message_user(
                    request,
                    cod_stock_warning(obj.order_id, short),
                    level=messages.WARNING,
                )
            if result.refusal:
                self.message_user(
                    request,
                    f"Order not moved: {result.refusal}",
                    level=messages.WARNING,
                )


@admin.register(ShipmentEvent)
class ShipmentEventAdmin(RoleAwareModelAdmin):
    """View-only surface for the append-only tracking trail.

    Staff with ``shipments.read`` can read it; add/change/delete are
    capability-less and refused even for superusers, with the model and
    queryset guards as the immutable layers behind it.
    """

    capability_map = {
        "view": SHIPMENT_READ,
        "add": None,
        "change": None,
        "delete": None,
    }
    list_display = ("shipment", "from_status", "to_status", "actor", "created_at")
    list_filter = ("to_status",)
    search_fields = (
        "shipment__tracking_number",
        "shipment__order__order_number",
        "actor__username",
    )
    readonly_fields = ("shipment", "from_status", "to_status", "actor", "created_at")
    # Newest first, overriding the model's oldest-first: operators read the
    # trail backwards, while the customer's tracking page reads it forward.
    ordering = ("-created_at", "-id")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ShippingProvider)
class ShippingProviderAdmin(RoleAwareModelAdmin):
    capability_map = SHIPPING_CAPABILITY_MAP
    list_display = ("code", "name", "is_active", "updated_at")
    list_filter = ("is_active",)
    search_fields = ("code", "name")
    ordering = ("code",)
