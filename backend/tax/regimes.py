"""Regime registry: GST, VAT, and whatever a downstream deploy registers.

A regime is a POLICY OBJECT, not a fork of the engine: it names its default
price basis and supplies small, regime-specific resolution hooks (GST resolves
an HSN code per line; VAT's country rate is just the place of supply). Adding a
regime downstream is one :func:`register_regime` call plus its rows in the
owner-maintained policy table - never a change to :mod:`tax.policy`.
"""

from .policy import (
    MERCHANDISE,
    SHIPPING,
    RoundingPolicy,
    TaxPolicy,
    TaxRule,
)


class TaxRegime:
    """Base regime. Subclasses may override the hooks, never the engine."""

    code = ""
    label = ""
    # The currency this regime's policies are normally denominated in; the
    # policy row still carries its own currency and nothing converts.
    default_currency = ""
    inclusive = True
    price_display = "inclusive"
    rounding = RoundingPolicy()
    discount_basis = "before_tax"
    shipping_taxability = "same_as_dominant_line"

    def resolve_tax_code(self, *, product_tax_code="", variant_tax_code=""):
        """The policy key for a line: variant first, then product, then default."""
        return (
            str(variant_tax_code or "").strip()
            or str(product_tax_code or "").strip()
            or "standard"
        )

    def resolve_hsn_code(self, *, product_hsn_code="", variant_hsn_code=""):
        """The HSN/SAC snapshotted with the line; empty when the catalogue has none."""
        return (
            str(variant_hsn_code or "").strip() or str(product_hsn_code or "").strip()
        )

    def build_policy(
        self,
        *,
        code,
        version,
        place_of_supply,
        rules,
        currency="",
        inclusive=None,
        rounding=None,
        seller_jurisdiction="",
        discount_basis=None,
        shipping_taxability=None,
        price_display=None,
    ):
        """Compose a :class:`TaxPolicy` with this regime's defaults.

        Downstream code builds a policy by calling this on its registered
        regime; the engine only ever sees the resulting value.
        """
        return TaxPolicy(
            code=code,
            version=str(version),
            seller_jurisdiction=seller_jurisdiction,
            place_of_supply=place_of_supply,
            currency=currency or self.default_currency,
            inclusive=self.inclusive if inclusive is None else inclusive,
            rules=tuple(rules),
            rounding=rounding or self.rounding,
            discount_basis=discount_basis or self.discount_basis,
            shipping_taxability=shipping_taxability or self.shipping_taxability,
            price_display=price_display or self.price_display,
            regime=self.code,
        )


class GSTRegime(TaxRegime):
    """India GST: HSN-resolved lines, CGST/SGST intra-state or IGST inter-state.

    The split is rule-set selection in the policy table (a policy keyed
    ``IN-KA`` may carry CGST+SGST; one keyed ``IN`` carries IGST), not a branch
    in code. Prices are inclusive by default, matching the storefront.
    """

    code = "IN-GST"
    label = "India GST"
    default_currency = "INR"
    inclusive = True
    price_display = "inclusive"
    rounding = RoundingPolicy(scope="line", mode="half_up")
    shipping_taxability = "same_as_dominant_line"

    def gst_components(self, *, place_of_supply, seller_jurisdiction):
        """Which GST components the intra/inter-state split implies.

        A helper for whoever seeds the policy table; the engine itself reads
        the rows, so a downstream regime can answer differently.
        """
        destination = str(place_of_supply or "").strip().upper()
        seller = str(seller_jurisdiction or "").strip().upper()
        if seller and destination and seller == destination:
            return ("cgst", "sgst")
        # Different state (or unknown state detail): one IGST component, the
        # same total, rather than a guessed intra-state split.
        return ("igst",)


class VATRegime(TaxRegime):
    """EU-style VAT: a country rate by place of supply, inclusive for B2C.

    B2B reverse charge is the same policy with the rule flipped; the engine
    records the rate and charges zero when the policy enables it. HSN/SAC is a
    GST concept, so VAT lines carry no HSN.
    """

    code = "EU-VAT"
    label = "EU VAT"
    default_currency = "EUR"
    inclusive = True
    price_display = "inclusive"
    rounding = RoundingPolicy(scope="line", mode="half_up")
    shipping_taxability = "always"

    def resolve_hsn_code(self, *, product_hsn_code="", variant_hsn_code=""):
        del product_hsn_code, variant_hsn_code
        return ""


_REGISTRY: dict[str, TaxRegime] = {}


def register_regime(regime):
    """Register (or replace) one regime object by its code."""
    if not getattr(regime, "code", ""):
        raise ValueError("a tax regime needs a non-empty code")
    _REGISTRY[regime.code] = regime
    return regime


def get_regime(code):
    try:
        return _REGISTRY[code]
    except KeyError:
        raise KeyError(f"unknown tax regime {code!r}") from None


def is_registered(code):
    return code in _REGISTRY


def registered_regimes():
    """The registered regime codes, sorted (admin choices, tests)."""
    return tuple(sorted(_REGISTRY))


register_regime(GSTRegime())
register_regime(VATRegime())


def standard_rule(tax_kind, rate, jurisdiction, *, inclusive=True, shipping=False):
    """A standard merchandise (and optionally shipping) rule."""
    applies = {MERCHANDISE, SHIPPING} if shipping else {MERCHANDISE}
    return TaxRule(
        tax_kind=tax_kind,
        rate=rate,
        jurisdiction=jurisdiction,
        inclusive=inclusive,
        applies_to=frozenset(applies),
    )


__all__ = [
    "GSTRegime",
    "VATRegime",
    "TaxRegime",
    "get_regime",
    "is_registered",
    "register_regime",
    "registered_regimes",
    "standard_rule",
]
