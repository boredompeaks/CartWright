from django.contrib import admin
from django.utils import timezone

from common.admin import RoleAwareModelAdmin
from common.audit import log_mutation, model_field_changes
from common.models import AuditEvent

from ..inventory import coupon_committed_uses
from ..models import Coupon


@admin.register(Coupon)
class CouponAdmin(RoleAwareModelAdmin):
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

    # The old value is read from the database: save_form already changed obj.
    def save_model(self, request, obj, form, change):
        if not change:
            return
        stored = (
            type(obj).objects.filter(pk=obj.pk).values_list(*self.list_editable).first()
        )
        before = dict(zip(self.list_editable, stored or (), strict=False))
        super().save_model(request, obj, form, change)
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
