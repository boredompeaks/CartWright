"""Admin for the owner-maintained tax policy table.

Rate management follows the configuration it changes, so both admins ride
``settings.manage`` (admin/superadmin), the same capability the store settings
surface uses. The order tax snapshot is view-only in the orders admin.
"""

from django.contrib import admin
from django.core.exceptions import ValidationError
from django.forms.models import BaseInlineFormSet

from common.admin import RoleAwareModelAdmin

from .models import TaxPolicy, TaxRate

TAX_MANAGE = "settings.manage"

TAX_CAPABILITY_MAP = {
    "view": TAX_MANAGE,
    "add": TAX_MANAGE,
    "change": TAX_MANAGE,
    "delete": TAX_MANAGE,
}


class TaxRateFormSet(BaseInlineFormSet):
    """Refuse overlapping targets among the rows saved together.

    A per-row ``TaxRate.clean`` only sees committed siblings, so two new
    inline forms for the same component could both validate before either is
    inserted. The engine fails closed on such a pair, but the owner should see
    the error on the form, not as a checkout refusal.
    """

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        seen = []
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            if not data or data.get("DELETE"):
                continue
            key = (data.get("tax_kind"), data.get("hsn_code"), data.get("tax_code"))
            targets = set(data.get("applies_to") or ())
            for other_key, other_targets in seen:
                if key == other_key and targets & other_targets:
                    raise ValidationError(
                        "Two rates for the same component and tax code overlap on "
                        + ", ".join(sorted(targets & other_targets))
                        + "; make their targets disjoint (merchandise vs shipping)."
                    )
            seen.append((key, targets))


class TaxRateInline(admin.TabularInline):
    model = TaxRate
    formset = TaxRateFormSet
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
