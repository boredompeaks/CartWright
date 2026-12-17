"""Admin for the owner-maintained tax policy table.

Rate management follows the configuration it changes, so both admins ride
``settings.manage`` (admin/superadmin), the same capability the store settings
surface uses. The order tax snapshot is view-only in the orders admin.
"""

from django.contrib import admin

from common.admin import RoleAwareModelAdmin

from .models import TaxPolicy, TaxRate

TAX_MANAGE = "settings.manage"

TAX_CAPABILITY_MAP = {
    "view": TAX_MANAGE,
    "add": TAX_MANAGE,
    "change": TAX_MANAGE,
    "delete": TAX_MANAGE,
}


class TaxRateInline(admin.TabularInline):
    model = TaxRate
    extra = 1
    fields = (
        "tax_kind",
        "rate",
        "jurisdiction",
        "inclusive",
        "applies_to",
        "tax_code",
        "hsn_code",
        "reverse_charge",
        "exempt",
        "exemption_reason",
    )


@admin.register(TaxPolicy)
class TaxPolicyAdmin(RoleAwareModelAdmin):
    capability_map = TAX_CAPABILITY_MAP
    list_display = (
        "code",
        "version",
        "regime",
        "place_of_supply",
        "currency",
        "effective_from",
        "effective_to",
    )
    list_filter = ("regime", "currency", "inclusive", "shipping_taxability")
    search_fields = ("code", "version", "place_of_supply")
    inlines = (TaxRateInline,)
    ordering = ("code", "-effective_from")


@admin.register(TaxRate)
class TaxRateAdmin(RoleAwareModelAdmin):
    capability_map = TAX_CAPABILITY_MAP
    list_display = ("policy", "tax_kind", "rate", "jurisdiction", "tax_code")
    list_filter = ("policy__regime", "inclusive", "exempt")
    search_fields = ("policy__code", "tax_kind", "tax_code", "hsn_code")
