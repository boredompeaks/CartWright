"""Owner-maintained, effective-dated tax policy table.

Rates are DATA rows, never constants in code: a policy version is a
``TaxPolicy`` row plus its ``TaxRate`` components, edited in the existing
admin. The pure engine (:mod:`tax.policy`) only ever sees values loaded from
here; there is no external tax service in the checkout path.
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from .regimes import get_regime, is_registered


def default_currency():
    """Store-config-driven currency, matching the orders money rows."""
    return settings.DEFAULT_CURRENCY


class TaxPolicy(models.Model):
    """One versioned policy: a regime's rate set for a place and currency.

    ``regime`` is any code registered in :mod:`tax.regimes`; downstream code
    registers its regime object and adds rows here without touching the engine.
    The most specific ``place_of_supply`` wins (``IN-KA`` over ``IN``), then
    the latest ``effective_from``, then the highest ``version`` string.
    """

    ROUNDING_SCOPES = [("line", "Per line"), ("invoice", "Per invoice")]
    ROUNDING_MODES = [("half_up", "Half up"), ("half_even", "Half even")]
    DISCOUNT_BASES = [
        ("before_tax", "Discount before tax"),
        ("after_tax", "Discount after tax"),
    ]
    SHIPPING_TAXABILITIES = [
        ("never", "Never taxed"),
        ("always", "Always taxed"),
        ("same_as_dominant_line", "Same as dominant line"),
        ("per_tax_code", "Per tax code"),
    ]
    PRICE_DISPLAYS = [
        ("inclusive", "Tax-inclusive"),
        ("exclusive", "Tax-exclusive"),
        ("both", "Show both"),
    ]

    regime = models.CharField(
        max_length=40,
        help_text="A regime code registered in tax.regimes (e.g. IN-GST, EU-VAT).",
    )
    code = models.CharField(max_length=60)
    version = models.CharField(
        max_length=40,
        help_text="Owner-chosen version label, snapshotted on every order.",
    )
    seller_jurisdiction = models.CharField(max_length=20, blank=True, default="")
    place_of_supply = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="ISO country or country-region this policy prices; blank = any.",
    )
    currency = models.CharField(
        max_length=3, default=default_currency, help_text="ISO 4217 code."
    )
    inclusive = models.BooleanField(
        default=True, help_text="Prices include tax by default."
    )
    rounding_scope = models.CharField(
        max_length=10, choices=ROUNDING_SCOPES, default="line"
    )
    rounding_mode = models.CharField(
        max_length=10, choices=ROUNDING_MODES, default="half_up"
    )
    discount_basis = models.CharField(
        max_length=20, choices=DISCOUNT_BASES, default="before_tax"
    )
    shipping_taxability = models.CharField(
        max_length=30,
        choices=SHIPPING_TAXABILITIES,
        default="same_as_dominant_line",
    )
    price_display = models.CharField(
        max_length=10, choices=PRICE_DISPLAYS, default="inclusive"
    )
    reverse_charge_enabled = models.BooleanField(
        default=False,
        help_text="B2B reverse-charge hook; off until a B2B channel needs it.",
    )
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("code", "-effective_from", "version")
        constraints = [
            models.UniqueConstraint(
                fields=("code", "version", "currency", "place_of_supply"),
                name="tax_policy_unique_version_place",
            ),
            models.CheckConstraint(
                condition=models.Q(effective_to__isnull=True)
                | models.Q(effective_to__gte=models.F("effective_from")),
                name="tax_policy_effective_window_ordered",
            ),
        ]
        verbose_name_plural = "tax policies"

    def __str__(self):
        scope = self.place_of_supply or "any place"
        return f"{self.code} {self.version} ({scope}, {self.currency})"

    def clean(self):
        if not is_registered(self.regime):
            raise ValidationError(
                {
                    "regime": (
                        f"{self.regime!r} is not a registered tax regime; "
                        "register it in tax.regimes first."
                    )
                }
            )


class TaxRate(models.Model):
    """One rate component of a policy (CGST 9%, SGST 9%, VAT 19%, ...).

    ``applies_to`` holds ``merchandise`` and/or ``shipping``. An empty
    ``hsn_code`` matches any HSN; a set value matches an HSN prefix, which is
    how a GST rate can be keyed per HSN class without a code branch.
    """

    APPLIES_CHOICES = [
        ("merchandise", "Merchandise"),
        ("shipping", "Shipping"),
    ]

    policy = models.ForeignKey(
        TaxPolicy, on_delete=models.CASCADE, related_name="rates"
    )
    tax_kind = models.CharField(
        max_length=40, help_text="Component name: cgst, sgst, igst, vat, state..."
    )
    jurisdiction = models.CharField(max_length=40, blank=True, default="")
    rate = models.DecimalField(
        max_digits=6, decimal_places=3, help_text="Percent, e.g. 9.000 or 19.000."
    )
    inclusive = models.BooleanField(default=True)
    applies_to = models.JSONField(
        default=list,
        help_text='List containing "merchandise" and/or "shipping".',
    )
    tax_code = models.CharField(max_length=40, default="standard")
    hsn_code = models.CharField(
        max_length=12,
        blank=True,
        default="",
        help_text="Optional HSN/SAC prefix this rate is keyed to.",
    )
    reverse_charge = models.BooleanField(default=False)
    exempt = models.BooleanField(default=False)
    exemption_reason = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ("policy", "tax_kind", "id")

    def __str__(self):
        return f"{self.policy.code} {self.tax_kind} {self.rate}%"

    def clean(self):
        allowed = {"merchandise", "shipping"}
        unknown = set(self.applies_to or ()) - allowed
        if unknown:
            raise ValidationError(
                {"applies_to": f"unknown target(s): {', '.join(sorted(unknown))}"}
            )
        if not self.applies_to:
            raise ValidationError({"applies_to": "pick at least one target"})
        if self.rate is not None and self.rate < 0:
            raise ValidationError({"rate": "a tax rate cannot be negative"})
        if self.exempt and not self.exemption_reason:
            raise ValidationError({"exemption_reason": "an exempt rate must say why"})
        if self.policy_id:
            try:
                get_regime(self.policy.regime)
            except KeyError:
                raise ValidationError(
                    {"policy": f"{self.policy.regime!r} is not registered"}
                ) from None
            # Overlap, not equality: two rows with the same component key may
            # coexist only when their targets are disjoint (merchandise vs
            # shipping). Two rows that both apply to the same target would
            # silently add both rates.
            mine = set(self.applies_to or ())
            siblings = TaxRate.objects.filter(
                policy_id=self.policy_id,
                tax_kind=self.tax_kind,
                tax_code=self.tax_code,
                hsn_code=self.hsn_code,
            ).exclude(pk=self.pk)
            for sibling in siblings:
                shared = mine & set(sibling.applies_to or ())
                if shared:
                    raise ValidationError(
                        {
                            "applies_to": (
                                f"overlaps rate #{sibling.pk} for the same "
                                f"component on {', '.join(sorted(shared))}"
                            )
                        }
                    )
