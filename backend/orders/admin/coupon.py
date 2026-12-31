"""Coupon administration."""

from django.contrib import admin
from django.utils import timezone

from common.admin import RoleAwareModelAdmin
from common.audit import log_mutation, model_field_changes
from common.models import AuditEvent

# The committed-uses count the coupon changelist displays (#236).
from ..inventory import coupon_committed_uses
from ..models import Coupon


@admin.register(Coupon)
class CouponAdmin(RoleAwareModelAdmin):
    # Promotions are marketing's domain and the map has no read-only split, so
    # every permission rides ``discounts.write``; least privilege means no other
    # role gets a coupon surface.
    capability_map = {
        "view": "discounts.write",
        "add": "discounts.write",
        "change": "discounts.write",
        "delete": "discounts.write",
    }
    list_display = (
        "code",
        "discount_type",
        "discount_value",
        "minimum_order_amount",
        "maximum_discount",
        "valid_from",
        "valid_until",
        "usage_display",
        "validity_state",
        "active",
    )
    list_editable = ("active",)
    list_filter = ("active", "discount_type")
    search_fields = ("code",)
    readonly_fields = ("used_count",)

    def save_model(self, request, obj, form, change):
        """Record the real before -> after value of a promotion edit.

        Django's own changelist-edit LogEntry names the column but not what it
        changed from or to. The snapshot is read from the DATABASE, not off the
        instance, because ``save_form`` has already applied the submitted values
        by the time ``save_model`` runs.
        """
        if not change:
            super().save_model(request, obj, form, change)
            return
        stored = (
            type(obj).objects.filter(pk=obj.pk).values_list(*self.list_editable).first()
        )
        before = dict(zip(self.list_editable, stored or (), strict=False))
        # Checkout moves used_count while this form is open: never write it back.
        obj.save(
            update_fields=[
                f.name
                for f in obj._meta.concrete_fields
                if not f.primary_key and f.name != "used_count"
            ]
        )
        changes = model_field_changes(obj, self.list_editable, before=before)
        if changes:
            log_mutation(
                request,
                obj,
                AuditEvent.EventType.CATALOGUE_UPDATED,
                "coupon_updated",
                AuditEvent.Source.ADMIN,
                changes=changes,
            )

    @admin.display(description="Usage")
    def usage_display(self, obj):
        # wt38-delta1 (#236): show effective uses (counter + capped COD
        # redemptions) so a limit raise is judged against the truth.
        committed = coupon_committed_uses(obj)
        if obj.usage_limit is None:
            return f"{committed} / ∞"
        return f"{committed} / {obj.usage_limit}"

    @admin.display(description="Validity", ordering="valid_until")
    def validity_state(self, obj):
        now = timezone.now()
        if not obj.active:
            return "inactive"
        if now < obj.valid_from:
            return "scheduled"
        if now > obj.valid_until:
            return "expired"
        return "running"
