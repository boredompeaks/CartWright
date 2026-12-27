"""Regime registry. A downstream regime is a registered object plus its rate rows,
never a change to :mod:`tax.policy`.
"""

import re
from dataclasses import replace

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

    def normalise_region(self, region):
        """The policy-table spelling of a free-text region."""
        return str(region or "").strip()

    def missing_components(self, kinds):
        """Components without which ``kinds`` would charge a partial rate."""
        return ()

    def accepts_region(self, region):
        """Whether a normalised region is one this regime can price."""
        return True

    def normalise_place(self, place):
        """A policy place as checkout spells it, or None if it can never match."""
        text = " ".join(str(place or "").split()).upper()
        if not text:
            return ""
        country, _, region = text.partition("-")
        if country not in _COUNTRY_CODES:
            return None
        region = self.normalise_region(region).upper()
        if not region:
            return country
        return f"{country}-{region}" if self.accepts_region(region) else None

    def conflicting_components(self, kinds):
        """Components of ``kinds`` that would charge the same tax twice."""
        return ()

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
        reverse_charge_enabled=False,
    ):
        """Compose a :class:`TaxPolicy` with this regime's defaults."""
        inclusive = self.inclusive if inclusive is None else inclusive
        return TaxPolicy(
            code=code,
            version=str(version),
            seller_jurisdiction=seller_jurisdiction,
            place_of_supply=place_of_supply,
            currency=currency or self.default_currency,
            inclusive=inclusive,
            rules=tuple(replace(rule, inclusive=inclusive) for rule in rules),
            rounding=rounding or self.rounding,
            discount_basis=discount_basis or self.discount_basis,
            shipping_taxability=shipping_taxability or self.shipping_taxability,
            price_display=price_display or self.price_display,
            reverse_charge_enabled=reverse_charge_enabled,
            regime=self.code,
        )


class GSTRegime(TaxRegime):
    """India GST. The CGST/SGST vs IGST split is policy-table data."""

    code = "IN-GST"
    label = "India GST"
    default_currency = "INR"
    inclusive = True
    price_display = "inclusive"
    rounding = RoundingPolicy(scope="line", mode="half_up")
    shipping_taxability = "same_as_dominant_line"

    def normalise_region(self, region):
        """Map a state name or alias to its GST code (``IN-KA`` passes through)."""
        text = " ".join(str(region or "").upper().replace("&", " AND ").split())
        if text.startswith("IN-"):
            text = text[3:]
        return _INDIA_STATE_CODES.get(text, text)

    def accepts_region(self, region):
        return region in _INDIA_STATE_CODES.values()

    def normalise_place(self, place):
        text = " ".join(str(place or "").split()).upper()
        if text in ("", "IN"):
            return text
        region = self.normalise_region(text)
        return f"IN-{region}" if self.accepts_region(region) else None

    def conflicting_components(self, kinds):
        present = set(kinds)
        intra = present & {"cgst", "sgst", "utgst"}
        if "igst" in present and intra:
            return ("igst", *sorted(intra))
        if {"sgst", "utgst"} <= present:
            return ("sgst", "utgst")
        return ()

    def missing_components(self, kinds):
        central = "cgst" in kinds
        state = bool({"sgst", "utgst"} & set(kinds))
        if central == state:
            return ()
        return ("sgst",) if central else ("cgst",)

    def gst_components(self, *, place_of_supply, seller_jurisdiction):
        """The components the intra/inter-state split implies, for seeding."""
        destination = str(place_of_supply or "").strip().upper()
        seller = str(seller_jurisdiction or "").strip().upper()
        if seller and destination and seller == destination:
            return ("cgst", "sgst")
        # Different state (or unknown state detail): one IGST component, the
        # same total, rather than a guessed intra-state split.
        return ("igst",)


class VATRegime(TaxRegime):
    """EU-style VAT: country rate, no HSN, reverse charge by policy flag."""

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


# ISO 3166-1 alpha-2, plus XI (Northern Ireland, EU VAT) and XK (Kosovo).
_COUNTRY_CODES = frozenset(
    re.findall(
        r"[A-Z]{2}",
        "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ "
        "BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR "
        "CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR "
        "GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU "
        "ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ "
        "LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ "
        "MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF "
        "PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI "
        "SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR "
        "TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS XI XK YE YT ZA ZM "
        "ZW ",
    )
)

# Indian state/UT names and common aliases -> GST state codes. This is a
# place vocabulary, not a tax rate: rates stay in the owner-maintained table.
_INDIA_STATE_CODES = {
    "ANDHRA PRADESH": "AP",
    "ARUNACHAL PRADESH": "AR",
    "ASSAM": "AS",
    "BIHAR": "BR",
    "CHHATTISGARH": "CG",
    "GOA": "GA",
    "GUJARAT": "GJ",
    "HARYANA": "HR",
    "HIMACHAL PRADESH": "HP",
    "JHARKHAND": "JH",
    "KARNATAKA": "KA",
    "KERALA": "KL",
    "MADHYA PRADESH": "MP",
    "MAHARASHTRA": "MH",
    "MANIPUR": "MN",
    "MEGHALAYA": "ML",
    "MIZORAM": "MZ",
    "NAGALAND": "NL",
    "ODISHA": "OR",
    "ORISSA": "OR",
    "PUNJAB": "PB",
    "RAJASTHAN": "RJ",
    "SIKKIM": "SK",
    "TAMIL NADU": "TN",
    "TELANGANA": "TS",
    "TRIPURA": "TR",
    "UTTAR PRADESH": "UP",
    "UTTARAKHAND": "UK",
    "UTTARANCHAL": "UK",
    "WEST BENGAL": "WB",
    "ANDAMAN AND NICOBAR ISLANDS": "AN",
    "CHANDIGARH": "CH",
    "DADRA AND NAGAR HAVELI AND DAMAN AND DIU": "DH",
    "DAMAN AND DIU": "DH",
    "DADRA AND NAGAR HAVELI": "DH",
    "DD": "DH",
    "DN": "DH",
    "DELHI": "DL",
    "JAMMU AND KASHMIR": "JK",
    "LADAKH": "LA",
    "LAKSHADWEEP": "LD",
    "PUDUCHERRY": "PY",
    "PONDICHERRY": "PY",
    "NEW DELHI": "DL",
    "TG": "TS",
    "OD": "OR",
    "CT": "CG",
    "UT": "UK",
}


def state_name(code):
    """The first listed name of a GST state code, or "" when unknown."""
    names = (name for name, value in _INDIA_STATE_CODES.items() if value == code)
    return next(names, "").title().replace(" And ", " and ")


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
