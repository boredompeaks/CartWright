"""Admin for the tax policy table, gated on ``settings.manage``."""

from django.contrib import admin
from django.core.exceptions import ValidationError
from django.forms.models import BaseInlineFormSet

from common.admin import RoleAwareModelAdmin

from .models import TaxPolicy, TaxRate
from .regimes import get_regime, is_registered

TAX_MANAGE = "settings.manage"

TAX_CAPABILITY_MAP = {
    "view": TAX_MANAGE,
    "add": TAX_MANAGE,
    "change": TAX_MANAGE,
    "delete": TAX_MANAGE,
}


class TaxRateFormSet(BaseInlineFormSet):
    """Refuse overlaps among rows saved together, which ``clean`` cannot see."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        seen = []
        for form in self.forms:
            data = form.cleaned_data
            if not data or data.get("DELETE"):
                continue
            kind = str(data.get("tax_kind")).casefold()
            key = (kind, data.get("hsn_code"), data.get("tax_code"))
            targets = set(data.get("applies_to") or ())
            for other_key, other_targets in seen:
                if key == other_key and targets & other_targets:
                    raise ValidationError(
                        "Two rates for the same component and tax code overlap on "
                        + ", ".join(sorted(targets & other_targets))
                        + "; make their targets disjoint (merchandise vs shipping)."
                    )
            seen.append((key, targets))
        self._refuse_partial_rate()
        self._refuse_stacked_rate()

    def _refuse_stacked_rate(self):
        if not is_registered(self.instance.regime):
            return
        regime = get_regime(self.instance.regime)
        rows: dict[tuple, list] = {}
        for form in self.forms:
            data = form.cleaned_data
            if not data or data.get("DELETE"):
                continue
            row = (data.get("hsn_code"), str(data.get("tax_kind")).casefold())
            for target in data.get("applies_to") or ():
                rows.setdefault((data.get("tax_code"), target), []).append(row)
        for (tax_code, target), group in sorted(rows.items()):
            # A line takes the generic rows plus those whose prefix its HSN has.
            for hsn in sorted({prefix for prefix, _ in group}):
                clash = regime.conflicting_components(
                    {kind for prefix, kind in group if hsn.startswith(prefix)}
                )
                if clash:
                    raise ValidationError(
                        f"{tax_code} {target}: {', '.join(clash)} together charge "
                        "the same tax twice."
                    )

    def _refuse_partial_rate(self):
        if not is_registered(self.instance.regime):
            return
        regime = get_regime(self.instance.regime)
        kinds: dict[tuple, set] = {}
        for form in self.forms:
            data = form.cleaned_data
            if not data or data.get("DELETE"):
                continue
            for target in data.get("applies_to") or ():
                key = (data.get("tax_code"), target)
                kinds.setdefault(key, set()).add(str(data.get("tax_kind")).casefold())
        for (tax_code, target), present in sorted(kinds.items()):
            missing = regime.missing_components(present)
            if missing:
                raise ValidationError(
                    f"{tax_code} {target}: add the {', '.join(missing)} component; "
                    "one half alone charges a partial rate."
                )


class TaxRateInline(admin.TabularInline):
    model = TaxRate
    formset = TaxRateFormSet
    extra = 1
    fields = (
        "tax_kind",
        "rate",
        "jurisdiction",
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
    list_filter = ("policy__regime", "exempt")
    search_fields = ("policy__code", "tax_kind", "tax_code", "hsn_code")

    # Read-only: rates are edited on their policy, where the set is checked whole.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
