"""Pure tax engine: property invariants first, then literal-oracle examples.

The property cases are deterministic (a seeded generator, no wall clock), and
they run under ``SimpleTestCase``, which Django refuses to let touch the
database - so "quote_tax does no I/O" is pinned by the harness itself, plus
the socket/clock patches in ``PurityTests``.
"""

import random
import socket
from datetime import date
from decimal import Decimal
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from common.money import quantize_money
from tax import regimes as regimes_module
from tax.models import TaxPolicy as TaxPolicyRow
from tax.models import TaxRate
from tax.policy import (
    InvalidTaxInput,
    NoMatchingTaxRule,
    RoundingPolicy,
    TaxableLine,
    TaxDestination,
    TaxLineQuote,
    TaxPolicy,
    TaxRateUnavailable,
    TaxRule,
    _reconcile,
    allocate_discount,
    build_policy,
    quote_tax,
    resolve_place_of_supply,
    select_policy,
    tax_share_for_return,
)
from tax.rates import effective_policy_rows, load_policy
from tax.regimes import (
    GSTRegime,
    TaxRegime,
    VATRegime,
    get_regime,
    is_registered,
    register_regime,
    standard_rule,
)


def _gst_policy(**overrides):
    values = {
        "code": "in-gst-18",
        "version": "2026-04-01",
        "seller_jurisdiction": "IN-KA",
        "place_of_supply": "IN-KA",
        "currency": "INR",
        "inclusive": True,
        "rules": (
            TaxRule(
                tax_kind="cgst",
                rate=Decimal("9"),
                jurisdiction="IN",
                inclusive=True,
                applies_to=frozenset({"merchandise", "shipping"}),
            ),
            TaxRule(
                tax_kind="sgst",
                rate=Decimal("9"),
                jurisdiction="IN",
                inclusive=True,
                applies_to=frozenset({"merchandise", "shipping"}),
            ),
        ),
    }
    values.update(overrides)
    return TaxPolicy(**values)


def _vat_policy(**overrides):
    values = {
        "code": "eu-vat-de-19",
        "version": "2026-01-01",
        "seller_jurisdiction": "DE",
        "place_of_supply": "DE",
        "currency": "EUR",
        "inclusive": True,
        "rules": (
            TaxRule(
                tax_kind="vat",
                rate=Decimal("19"),
                jurisdiction="DE",
                inclusive=True,
                applies_to=frozenset({"merchandise", "shipping"}),
            ),
        ),
    }
    values.update(overrides)
    return TaxPolicy(**values)


def _line(key="a", price="1000.00", quantity=1, tax_code="standard", hsn=""):
    return TaxableLine(
        key=key,
        tax_code=tax_code,
        unit_price=Decimal(price),
        quantity=quantity,
        hsn_code=hsn,
    )


def _amounts(quote, kind=None):
    return [
        line.amount for line in quote.lines if kind is None or line.tax_kind == kind
    ]


class QuoteTaxPropertyTests(SimpleTestCase):
    """Seeded property cases over the invariants the money path relies on."""

    CASES = 250

    def _random_case(self, rng):
        rules = []
        for kind in ("cgst", "sgst", "cess"):
            if rng.random() < 0.7:
                rules.append(
                    TaxRule(
                        tax_kind=kind,
                        rate=Decimal(
                            rng.choice(["0", "2.5", "5", "9", "12", "18", "28"])
                        ),
                        jurisdiction="IN",
                        inclusive=rng.random() < 0.5,
                        applies_to=frozenset(
                            {"merchandise", "shipping"}
                            if rng.random() < 0.5
                            else {"merchandise"}
                        ),
                        tax_code=rng.choice(["standard", "reduced"]),
                    )
                )
        if not rules:
            rules.append(
                TaxRule(
                    tax_kind="vat",
                    rate=Decimal("19"),
                    jurisdiction="DE",
                    inclusive=True,
                    applies_to=frozenset({"merchandise", "shipping"}),
                )
            )
        policy = TaxPolicy(
            code="prop",
            version="1",
            seller_jurisdiction="IN-KA",
            place_of_supply="IN-KA",
            currency=rng.choice(["INR", "USD", "EUR"]),
            inclusive=rng.random() < 0.5,
            rules=tuple(rules),
            rounding=RoundingPolicy(
                scope=rng.choice(["line", "invoice"]),
                mode=rng.choice(["half_up", "half_even"]),
            ),
            discount_basis=rng.choice(["before_tax", "after_tax"]),
            shipping_taxability=rng.choice(
                ["never", "always", "same_as_dominant_line"]
            ),
        )
        tax_codes = sorted({rule.tax_code for rule in rules})
        lines = tuple(
            _line(
                key=f"L{index}",
                price=Decimal(rng.randrange(0, 500000)) / 100,
                quantity=rng.randrange(1, 5),
                tax_code=rng.choice(tax_codes),
            )
            for index in range(rng.randrange(1, 5))
        )
        gross = sum((line.gross for line in lines), Decimal("0.00"))
        discount = Decimal("0.00")
        if gross > 0:
            discount = quantize_money(
                gross * Decimal(rng.randrange(0, 30)) / Decimal("100")
            )
        shares = allocate_discount(lines, discount, currency=policy.currency)
        lines = tuple(
            TaxableLine(
                key=line.key,
                tax_code=line.tax_code,
                unit_price=line.unit_price,
                quantity=line.quantity,
                discount_share=shares[line.key],
            )
            for line in lines
        )
        shipping = Decimal(rng.randrange(0, 20000)) / 100
        dominant = sorted(lines, key=lambda line: (-line.gross, line.key))[0]
        if not any(
            "shipping" in rule.applies_to
            and rule.tax_code == dominant.tax_code
            and (
                not rule.hsn_code
                or str(dominant.hsn_code or "").startswith(rule.hsn_code)
            )
            for rule in rules
        ):
            shipping = Decimal("0.00")
        return policy, lines, discount, shipping

    def test_line_tax_sums_reconcile_to_quote_total(self):
        rng = random.Random(20261217)
        for _ in range(self.CASES):
            policy, lines, _discount, shipping = self._random_case(rng)
            quote = quote_tax(policy=policy, lines=lines, shipping_amount=shipping)
            self.assertEqual(sum(_amounts(quote), Decimal("0.00")), quote.tax_total)
            self.assertEqual(
                quote.merchandise_tax + quote.shipping_tax, quote.tax_total
            )
            self.assertTrue(all(amount >= 0 for amount in _amounts(quote)))

    def test_quote_is_deterministic(self):
        rng = random.Random(7)
        for _ in range(self.CASES):
            policy, lines, _discount, shipping = self._random_case(rng)
            first = quote_tax(policy=policy, lines=lines, shipping_amount=shipping)
            second = quote_tax(policy=policy, lines=lines, shipping_amount=shipping)
            self.assertEqual(first, second)

    def test_inclusive_payable_is_the_merchandise_plus_shipping(self):
        rng = random.Random(11)
        for _ in range(self.CASES):
            policy, lines, _discount, shipping = self._random_case(rng)
            if not policy.inclusive:
                continue
            if any(not rule.inclusive for rule in policy.rules):
                continue
            quote = quote_tax(policy=policy, lines=lines, shipping_amount=shipping)
            net = sum(
                (line.gross - line.discount_share for line in lines), Decimal("0.00")
            )
            self.assertEqual(quote.payable_total, net + shipping)

    def test_exclusive_payable_adds_exactly_the_exclusive_tax(self):
        rng = random.Random(13)
        for _ in range(self.CASES):
            policy, lines, _discount, shipping = self._random_case(rng)
            quote = quote_tax(policy=policy, lines=lines, shipping_amount=shipping)
            net = sum(
                (line.gross - line.discount_share for line in lines), Decimal("0.00")
            )
            self.assertEqual(quote.payable_total, net + shipping + quote.tax_payable)

    def test_no_amount_depends_on_the_currency_beyond_its_exponent(self):
        # Two 2-dp currencies with identical policy numbers must price
        # identically: no conversion, no currency-specific rate.
        rng = random.Random(17)
        for _ in range(self.CASES // 5):
            policy, lines, _discount, shipping = self._random_case(rng)
            policy = TaxPolicy(
                code=policy.code,
                version=policy.version,
                seller_jurisdiction=policy.seller_jurisdiction,
                place_of_supply=policy.place_of_supply,
                currency="USD",
                inclusive=policy.inclusive,
                rules=policy.rules,
                rounding=policy.rounding,
                discount_basis=policy.discount_basis,
                shipping_taxability=policy.shipping_taxability,
            )
            other = TaxPolicy(
                code=policy.code,
                version=policy.version,
                seller_jurisdiction=policy.seller_jurisdiction,
                place_of_supply=policy.place_of_supply,
                currency="EUR",
                inclusive=policy.inclusive,
                rules=policy.rules,
                rounding=policy.rounding,
                discount_basis=policy.discount_basis,
                shipping_taxability=policy.shipping_taxability,
            )
            first = quote_tax(policy=policy, lines=lines, shipping_amount=shipping)
            second = quote_tax(policy=other, lines=lines, shipping_amount=shipping)
            self.assertEqual(_amounts(first), _amounts(second))
            self.assertEqual(first.tax_total, second.tax_total)
            self.assertEqual(first.payable_total, second.payable_total)

    def test_per_line_totals_do_not_depend_on_input_order(self):
        rng = random.Random(23)
        for _ in range(self.CASES // 5):
            policy, lines, _discount, shipping = self._random_case(rng)
            quote = quote_tax(policy=policy, lines=lines, shipping_amount=shipping)
            shuffled = list(lines)
            rng.shuffle(shuffled)
            other = quote_tax(
                policy=policy, lines=tuple(shuffled), shipping_amount=shipping
            )
            self.assertEqual(quote.tax_total, other.tax_total)
            for line in lines:
                self.assertEqual(
                    sum(
                        (q.amount for q in quote.lines if q.line_key == line.key),
                        Decimal("0.00"),
                    ),
                    sum(
                        (q.amount for q in other.lines if q.line_key == line.key),
                        Decimal("0.00"),
                    ),
                )

    def test_discount_allocation_sums_exactly_across_random_splits(self):
        rng = random.Random(29)
        for _ in range(self.CASES):
            lines = tuple(
                _line(key=f"L{index}", price=Decimal(rng.randrange(0, 100000)) / 100)
                for index in range(rng.randrange(1, 6))
            )
            gross = sum((line.gross for line in lines), Decimal("0.00"))
            discount = quantize_money(
                gross * Decimal(rng.randrange(0, 100)) / Decimal("100")
            )
            shares = allocate_discount(lines, discount, currency="INR")
            self.assertEqual(sum(shares.values(), Decimal("0.00")), discount)
            for line in lines:
                self.assertLessEqual(shares[line.key], line.gross)
                self.assertEqual(
                    shares[line.key], shares[line.key].quantize(Decimal("0.01"))
                )


class GstExampleTests(SimpleTestCase):
    """GST: HSN-keyed lines, inclusive split, and the snapshot's literal numbers."""

    def test_inclusive_18_percent_splits_into_two_9_percent_components(self):
        quote = quote_tax(
            policy=_gst_policy(), lines=[_line(price="1000.00")], shipping_amount=0
        )
        self.assertEqual(_amounts(quote, "cgst"), [Decimal("76.27")])
        self.assertEqual(_amounts(quote, "sgst"), [Decimal("76.27")])
        self.assertEqual(quote.tax_total, Decimal("152.54"))
        # Inclusive: the customer pays the same 1000.00.
        self.assertEqual(quote.payable_total, Decimal("1000.00"))

    def test_exclusive_18_percent_adds_nine_plus_nine(self):
        policy = _gst_policy(
            inclusive=False,
            rules=(
                TaxRule("cgst", Decimal("9"), "IN", False),
                TaxRule("sgst", Decimal("9"), "IN", False),
            ),
        )
        quote = quote_tax(
            policy=policy, lines=[_line(price="1000.00")], shipping_amount=0
        )
        self.assertEqual(_amounts(quote, "cgst"), [Decimal("90.00")])
        self.assertEqual(_amounts(quote, "sgst"), [Decimal("90.00")])
        self.assertEqual(quote.tax_total, Decimal("180.00"))
        self.assertEqual(quote.payable_total, Decimal("1180.00"))

    def test_hsn_prefix_selects_a_more_specific_rate(self):
        policy = _gst_policy(
            rules=(
                TaxRule("gst", Decimal("18"), "IN", True, hsn_code="3304"),
                TaxRule("gst", Decimal("28"), "IN", True),
            )
        )
        quote = quote_tax(
            policy=policy,
            lines=[_line(price="118.00", hsn="33049910")],
            shipping_amount=0,
        )
        self.assertEqual(_amounts(quote, "gst"), [Decimal("18.00")])
        other = quote_tax(
            policy=policy, lines=[_line(price="118.00", hsn="1111")], shipping_amount=0
        )
        self.assertEqual(_amounts(other, "gst"), [Decimal("25.81")])

    def test_shipping_is_taxed_at_the_dominant_lines_rate(self):
        policy = _gst_policy(
            rules=(
                TaxRule(
                    "gst",
                    Decimal("5"),
                    "IN",
                    True,
                    applies_to=frozenset({"merchandise", "shipping"}),
                    tax_code="reduced",
                ),
                TaxRule(
                    "gst",
                    Decimal("18"),
                    "IN",
                    True,
                    applies_to=frozenset({"merchandise", "shipping"}),
                    tax_code="standard",
                ),
            )
        )
        lines = [
            _line(key="small", price="100.00", tax_code="reduced"),
            _line(key="big", price="1000.00", tax_code="standard"),
        ]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=Decimal("118.00"))
        shipping = [line for line in quote.lines if line.is_shipping]
        self.assertEqual(len(shipping), 1)
        self.assertEqual(shipping[0].base, Decimal("100.00"))
        self.assertEqual(shipping[0].amount, Decimal("18.00"))

    def test_shipping_never_taxable_emits_no_shipping_line(self):
        policy = _gst_policy(shipping_taxability="never")
        quote = quote_tax(
            policy=policy, lines=[_line()], shipping_amount=Decimal("50.00")
        )
        self.assertFalse([line for line in quote.lines if line.is_shipping])
        self.assertEqual(quote.shipping_tax, Decimal("0.00"))


class RoundingTests(SimpleTestCase):
    def _policy(self, scope="line", mode="half_up"):
        return TaxPolicy(
            code="r",
            version="1",
            seller_jurisdiction="",
            place_of_supply="",
            currency="INR",
            inclusive=False,
            rules=(TaxRule("t", Decimal("0.125"), "IN", False),),
            rounding=RoundingPolicy(scope=scope, mode=mode),
        )

    def test_half_up_and_half_even_differ_on_an_exact_half(self):
        line = _line(price="100.00")
        up = quote_tax(
            policy=self._policy(mode="half_up"), lines=[line], shipping_amount=0
        )
        even = quote_tax(
            policy=self._policy(mode="half_even"), lines=[line], shipping_amount=0
        )
        self.assertEqual(up.tax_total, Decimal("0.13"))
        self.assertEqual(even.tax_total, Decimal("0.12"))

    def test_line_scope_hands_the_residual_to_the_largest_line(self):
        policy = self._policy(scope="line")
        lines = [
            _line(key="a", price="6.00"),
            _line(key="b", price="5.00"),
            _line(key="c", price="4.00"),
        ]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=0)
        # exact 0.006 / 0.005 / 0.004 -> target 0.02; each rounds to 0.01 and
        # the -0.01 residual comes off the largest base first.
        self.assertEqual(
            _amounts(quote), [Decimal("0.00"), Decimal("0.01"), Decimal("0.01")]
        )

    def test_invoice_scope_distributes_by_largest_remainder(self):
        policy = self._policy(scope="invoice")
        lines = [
            _line(key="a", price="6.00"),
            _line(key="b", price="5.00"),
            _line(key="c", price="4.00"),
        ]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=0)
        # target 0.02, floors 0; remainders 0.006 > 0.005 > 0.004.
        self.assertEqual(
            _amounts(quote), [Decimal("0.01"), Decimal("0.01"), Decimal("0.00")]
        )

    def test_refuses_a_currency_with_no_minor_unit(self):
        policy = TaxPolicy(
            code="x",
            version="1",
            seller_jurisdiction="",
            place_of_supply="",
            currency="XAU",
            inclusive=True,
            rules=(TaxRule("vat", Decimal("19"), "DE", True),),
        )
        with self.assertRaises(InvalidTaxInput):
            quote_tax(policy=policy, lines=[_line()], shipping_amount=0)
        # With no components the guard itself must refuse: a later rounding
        # call would not be reached, which is what this pins.
        with self.assertRaises(InvalidTaxInput):
            quote_tax(policy=policy, lines=[], shipping_amount=0)


class RefusalTests(SimpleTestCase):
    def test_a_line_with_no_matching_rule_refuses(self):
        with self.assertRaises(NoMatchingTaxRule):
            quote_tax(
                policy=_gst_policy(),
                lines=[_line(tax_code="luxury")],
                shipping_amount=0,
            )

    def test_a_policy_with_no_rules_refuses_at_construction(self):
        with self.assertRaises(TaxRateUnavailable):
            TaxPolicy(
                code="empty",
                version="1",
                seller_jurisdiction="",
                place_of_supply="",
                currency="INR",
                inclusive=True,
                rules=(),
            )

    def test_taxable_shipping_with_no_shipping_rule_refuses(self):
        policy = _gst_policy(
            rules=(TaxRule("gst", Decimal("18"), "IN", True),),
            shipping_taxability="always",
        )
        with self.assertRaises(NoMatchingTaxRule):
            quote_tax(policy=policy, lines=[_line()], shipping_amount=Decimal("10.00"))

    def test_a_negative_discount_share_refuses(self):
        line = TaxableLine(
            key="a",
            tax_code="standard",
            unit_price=Decimal("10.00"),
            quantity=1,
            discount_share=Decimal("-0.01"),
        )
        with self.assertRaises(InvalidTaxInput):
            quote_tax(policy=_gst_policy(), lines=[line], shipping_amount=0)


class ZeroOutcomeTests(SimpleTestCase):
    def test_exempt_rule_is_an_explicit_zero_with_a_reason(self):
        policy = _vat_policy(
            rules=(
                TaxRule(
                    "vat",
                    Decimal("19"),
                    "DE",
                    True,
                    exempt=True,
                    exemption_reason="zero-rated export",
                ),
            )
        )
        quote = quote_tax(policy=policy, lines=[_line()], shipping_amount=0)
        self.assertEqual(quote.tax_total, Decimal("0.00"))
        self.assertEqual(quote.lines[0].exemption_reason, "zero-rated export")

    def test_reverse_charge_records_the_rate_and_charges_zero(self):
        policy = _vat_policy(
            reverse_charge_enabled=True,
            rules=(TaxRule("vat", Decimal("19"), "DE", True, reverse_charge=True),),
        )
        quote = quote_tax(policy=policy, lines=[_line()], shipping_amount=0)
        self.assertEqual(quote.lines[0].rate, Decimal("19"))
        self.assertEqual(quote.lines[0].amount, Decimal("0.00"))
        self.assertTrue(quote.lines[0].reverse_charge)
        self.assertEqual(quote.lines[0].exemption_reason, "reverse charge")
        self.assertEqual(quote.tax_total, Decimal("0.00"))

    def test_reverse_charge_hook_off_charges_normally(self):
        policy = _vat_policy(
            reverse_charge_enabled=False,
            rules=(TaxRule("vat", Decimal("19"), "DE", True, reverse_charge=True),),
        )
        quote = quote_tax(policy=policy, lines=[_line()], shipping_amount=0)
        self.assertEqual(quote.lines[0].amount, Decimal("159.66"))
        self.assertFalse(quote.lines[0].reverse_charge)


class DiscountBasisTests(SimpleTestCase):
    def test_before_tax_reduces_the_base(self):
        policy = _gst_policy()
        lines = [
            TaxableLine(
                key="a",
                tax_code="standard",
                unit_price=Decimal("1180.00"),
                quantity=1,
                discount_share=Decimal("180.00"),
            )
        ]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=0)
        # 1000.00 gross after the discount, 152.54 of it tax -> 847.46 net.
        self.assertEqual(quote.lines[0].base, Decimal("847.46"))
        self.assertEqual(quote.tax_total, Decimal("152.54"))

    def test_after_tax_keeps_the_base_and_only_reduces_payable(self):
        policy = _gst_policy(discount_basis="after_tax")
        lines = [
            TaxableLine(
                key="a",
                tax_code="standard",
                unit_price=Decimal("1180.00"),
                quantity=1,
                discount_share=Decimal("180.00"),
            )
        ]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=0)
        # The taxable base is the NET value (1180 gross - 180 tax) in both
        # bases; the discount only changes what is payable.
        self.assertEqual(quote.lines[0].base, Decimal("1000.00"))
        self.assertEqual(quote.tax_total, Decimal("180.00"))
        self.assertEqual(quote.payable_total, Decimal("1000.00"))


class PlaceOfSupplyTests(SimpleTestCase):
    def test_goods_use_the_ship_to_destination(self):
        place = resolve_place_of_supply(
            TaxDestination(country="IN", region="Karnataka", postal_code="560001"),
            seller_jurisdiction="IN-KA",
            lines=[_line()],
        )
        self.assertEqual(place, "IN-KARNATAKA")

    def test_b2b_services_use_the_registration_jurisdiction(self):
        place = resolve_place_of_supply(
            TaxDestination(country="IN", region="Karnataka"),
            seller_jurisdiction="IN-KA",
            lines=[TaxableLine("s", "standard", Decimal("10.00"), 1, kind="service")],
            customer_tax_id="DE123",
            customer_jurisdiction="DE-BE",
        )
        self.assertEqual(place, "DE-BE")

    def test_an_empty_destination_refuses(self):
        with self.assertRaises(TaxRateUnavailable):
            resolve_place_of_supply(
                TaxDestination(), seller_jurisdiction="IN-KA", lines=[_line()]
            )


class SelectPolicyTests(SimpleTestCase):
    def _row(self, **overrides):
        values = {
            "code": "in-gst",
            "version": "2026-04-01",
            "currency": "INR",
            "place_of_supply": "IN",
            "effective_from": date(2026, 4, 1),
            "effective_to": None,
            "inclusive": True,
            "rounding_scope": "line",
            "rounding_mode": "half_up",
            "discount_basis": "before_tax",
            "shipping_taxability": "same_as_dominant_line",
            "price_display": "inclusive",
            "reverse_charge_enabled": False,
            "regime": "IN-GST",
            "rules": [TaxRule("cgst", Decimal("9"), "IN", True)],
        }
        values.update(overrides)
        return type("Row", (), values)()

    def test_the_most_specific_place_wins(self):
        country = self._row(place_of_supply="IN", version="country")
        state = self._row(place_of_supply="IN-KA", version="state")
        policy = select_policy(
            place_of_supply="IN-KA",
            currency="INR",
            as_of=date(2026, 12, 17),
            rates=[country, state],
        )
        self.assertEqual(policy.version, "state")

    def test_a_later_start_does_not_silently_win(self):
        old = self._row(version="old", effective_from=date(2026, 1, 1))
        new = self._row(version="new", effective_from=date(2026, 6, 1))
        with self.assertRaises(TaxRateUnavailable):
            select_policy(
                place_of_supply="IN-KA",
                currency="INR",
                as_of=date(2026, 12, 17),
                rates=[new, old],
            )

    def test_a_higher_version_does_not_silently_win(self):
        for older, newer in (("9", "10"), ("v2", "v10"), ("2026-4-1", "2026-10-1")):
            with self.assertRaises(TaxRateUnavailable):
                select_policy(
                    place_of_supply="IN",
                    currency="INR",
                    as_of=date(2026, 12, 17),
                    rates=[self._row(version=newer), self._row(version=older)],
                )

    def test_no_effective_row_refuses(self):
        row = self._row(effective_to=date(2026, 1, 1))
        with self.assertRaises(TaxRateUnavailable):
            select_policy(
                place_of_supply="IN-KA",
                currency="INR",
                as_of=date(2026, 12, 17),
                rates=[row],
            )

    def test_a_row_in_another_currency_does_not_match(self):
        with self.assertRaises(TaxRateUnavailable):
            select_policy(
                place_of_supply="IN-KA",
                currency="EUR",
                as_of=date(2026, 12, 17),
                rates=[self._row()],
            )


class RegimeRegistryValueTests(SimpleTestCase):
    """The policy-object hooks: downstream extension needs these stable."""

    def test_tax_code_prefers_variant_then_product_then_standard(self):
        regime = GSTRegime()
        self.assertEqual(
            regime.resolve_tax_code(
                variant_tax_code="luxury", product_tax_code="standard"
            ),
            "luxury",
        )
        self.assertEqual(regime.resolve_tax_code(product_tax_code="reduced"), "reduced")
        self.assertEqual(regime.resolve_tax_code(), "standard")
        self.assertEqual(regime.resolve_tax_code(variant_tax_code="  "), "standard")

    def test_hsn_prefers_variant_then_product(self):
        regime = GSTRegime()
        # VAT has no HSN concept and never invents one.
        self.assertEqual(
            VATRegime().resolve_hsn_code(
                product_hsn_code="1111", variant_hsn_code="2222"
            ),
            "",
        )
        self.assertEqual(
            regime.resolve_hsn_code(variant_hsn_code="3304", product_hsn_code="1111"),
            "3304",
        )
        self.assertEqual(regime.resolve_hsn_code(product_hsn_code="1111"), "1111")
        self.assertEqual(regime.resolve_hsn_code(), "")

    def test_gst_policy_builder_takes_regime_defaults(self):
        policy = GSTRegime().build_policy(
            code="in-gst",
            version="1",
            place_of_supply="IN-KA",
            rules=[standard_rule("cgst", Decimal("9"), "IN")],
        )
        self.assertEqual(policy.currency, "INR")
        self.assertTrue(policy.inclusive)
        self.assertEqual(policy.rounding, RoundingPolicy(scope="line", mode="half_up"))
        self.assertEqual(policy.price_display, "inclusive")
        self.assertEqual(policy.shipping_taxability, "same_as_dominant_line")
        self.assertEqual(policy.regime, "IN-GST")
        self.assertEqual(policy.code, "in-gst")
        self.assertEqual(policy.version, "1")
        self.assertEqual(policy.place_of_supply, "IN-KA")
        self.assertEqual(policy.seller_jurisdiction, "")
        self.assertIs(policy.rounding, GSTRegime.rounding)
        self.assertEqual(policy.discount_basis, "before_tax")

    def test_policy_builder_overrides_beat_regime_defaults(self):
        policy = GSTRegime().build_policy(
            code="x",
            version="2",
            place_of_supply="IN-MH",
            rules=[standard_rule("igst", Decimal("18"), "IN")],
            currency="USD",
            inclusive=False,
            seller_jurisdiction="IN-KA",
        )
        self.assertEqual(policy.currency, "USD")
        self.assertFalse(policy.inclusive)
        self.assertEqual(policy.seller_jurisdiction, "IN-KA")
        self.assertEqual(policy.version, "2")

    def test_vat_policy_builder_is_inclusive_euro_by_default(self):
        policy = VATRegime().build_policy(
            code="eu-vat",
            version="1",
            place_of_supply="DE",
            rules=[standard_rule("vat", Decimal("19"), "DE")],
        )
        self.assertEqual(policy.currency, "EUR")
        self.assertTrue(policy.inclusive)
        self.assertEqual(policy.shipping_taxability, "always")

    def test_gst_components_split_by_state(self):
        gst = GSTRegime()
        self.assertEqual(
            gst.gst_components(place_of_supply="IN-KA", seller_jurisdiction="IN-KA"),
            ("cgst", "sgst"),
        )
        self.assertEqual(
            gst.gst_components(place_of_supply="IN-MH", seller_jurisdiction="IN-KA"),
            ("igst",),
        )
        self.assertEqual(
            gst.gst_components(place_of_supply="", seller_jurisdiction=""),
            ("igst",),
        )
        # An unknown literal code never counts as a state match.
        self.assertEqual(
            gst.gst_components(place_of_supply="", seller_jurisdiction="XXXX"),
            ("igst",),
        )
        self.assertEqual(
            gst.gst_components(place_of_supply="XXXX", seller_jurisdiction=""),
            ("igst",),
        )
        self.assertEqual(
            gst.gst_components(place_of_supply=" in-ka ", seller_jurisdiction="in-ka"),
            ("cgst", "sgst"),
        )

    def test_standard_rule_targets_and_inclusive_flag(self):
        rule = standard_rule("cgst", Decimal("9"), "IN", shipping=True)
        self.assertEqual(rule.tax_kind, "cgst")
        self.assertEqual(rule.rate, Decimal("9"))
        self.assertEqual(rule.jurisdiction, "IN")
        self.assertEqual(rule.applies_to, frozenset({"merchandise", "shipping"}))
        self.assertTrue(rule.inclusive)
        self.assertEqual(
            standard_rule("vat", Decimal("19"), "DE").applies_to,
            frozenset({"merchandise"}),
        )

    def test_registering_another_regime_extends_the_registry(self):
        class ProbeRegime(TaxRegime):
            code = "PROBE-TEST"

        register_regime(ProbeRegime())
        try:
            self.assertIsInstance(get_regime("PROBE-TEST"), ProbeRegime)
            self.assertTrue(is_registered("PROBE-TEST"))
        finally:
            regimes_module._REGISTRY.pop("PROBE-TEST", None)
        with self.assertRaisesRegex(KeyError, "unknown tax regime"):
            get_regime("PROBE-TEST")

    def test_a_regime_needs_a_code(self):
        with self.assertRaises(ValueError):
            register_regime(TaxRegime())
        # An object with no code attribute at all is still a ValueError.
        with self.assertRaises(ValueError):
            register_regime(object())


class RateTableLoaderTests(TestCase):
    """The one ORM read: effective rows -> policy value (no network, no clock)."""

    def _policy(self, **overrides):
        values = {
            "regime": "IN-GST",
            "code": "in-gst",
            "version": "2026-04-01",
            "place_of_supply": "",
            "currency": "INR",
            "inclusive": True,
            "rounding_scope": "line",
            "rounding_mode": "half_up",
            "discount_basis": "before_tax",
            "shipping_taxability": "same_as_dominant_line",
            "price_display": "inclusive",
            "reverse_charge_enabled": False,
            "effective_from": date(2026, 1, 1),
        }
        values.update(overrides)
        return TaxPolicyRow.objects.create(**values)

    def _rate(self, policy, **overrides):
        values = {
            "tax_kind": "cgst",
            "rate": Decimal("9"),
            "jurisdiction": "IN",
            "applies_to": ["merchandise", "shipping"],
            "tax_code": "standard",
        }
        values.update(overrides)
        return TaxRate.objects.create(policy=policy, **values)

    def test_load_maps_rows_and_rules_into_the_pure_value(self):
        policy = self._policy(place_of_supply="IN")
        self._rate(
            policy,
            hsn_code="3304",
            reverse_charge=True,
            exempt=True,
            exemption_reason="x",
        )
        loaded = load_policy(
            place_of_supply="IN-KA", currency="INR", as_of=date(2026, 6, 1)
        )
        self.assertEqual(loaded.code, "in-gst")
        self.assertEqual(loaded.version, "2026-04-01")
        self.assertEqual(loaded.currency, "INR")
        self.assertEqual(loaded.regime, "IN-GST")
        rule = loaded.rules[0]
        self.assertEqual(rule.tax_kind, "cgst")
        self.assertEqual(rule.rate, Decimal("9.000"))
        self.assertEqual(rule.applies_to, frozenset({"merchandise", "shipping"}))
        self.assertEqual(rule.hsn_code, "3304")
        self.assertTrue(rule.reverse_charge)
        self.assertTrue(rule.exempt)
        self.assertEqual(rule.exemption_reason, "x")

    def test_the_effective_window_filters_rows(self):
        policy = self._policy(effective_from=date(2027, 1, 1))
        self._rate(policy)
        self.assertEqual(
            effective_policy_rows(currency="INR", as_of=date(2026, 6, 1)), []
        )
        with self.assertRaises(TaxRateUnavailable):
            load_policy(place_of_supply="IN-KA", currency="INR", as_of=date(2026, 6, 1))

    def test_the_currency_filters_rows(self):
        policy = self._policy(currency="EUR")
        self._rate(policy)
        self.assertEqual(
            effective_policy_rows(currency="INR", as_of=date(2026, 6, 1)), []
        )

    def test_the_regime_filter_narrows_rows(self):
        policy = self._policy(regime="IN-GST")
        self._rate(policy)
        self.assertEqual(
            len(
                effective_policy_rows(
                    currency="INR", as_of=date(2026, 6, 1), regime="EU-VAT"
                )
            ),
            0,
        )
        self.assertEqual(
            len(
                effective_policy_rows(
                    currency="INR", as_of=date(2026, 6, 1), regime="IN-GST"
                )
            ),
            1,
        )

    def test_a_loader_row_carries_every_field(self):
        policy = self._policy(
            place_of_supply="IN-KA",
            version=7,
            reverse_charge_enabled=True,
            effective_to=date(2026, 12, 31),
        )
        self._rate(policy)
        row = effective_policy_rows(currency="INR", as_of=date(2026, 6, 1))[0]
        self.assertEqual(row.code, "in-gst")
        self.assertEqual(row.version, "7")
        self.assertEqual(row.regime, "IN-GST")
        self.assertEqual(row.place_of_supply, "IN-KA")
        self.assertEqual(row.currency, "INR")
        self.assertTrue(row.inclusive)
        self.assertEqual(row.rounding_scope, "line")
        self.assertEqual(row.rounding_mode, "half_up")
        self.assertEqual(row.discount_basis, "before_tax")
        self.assertEqual(row.shipping_taxability, "same_as_dominant_line")
        self.assertEqual(row.price_display, "inclusive")
        self.assertTrue(row.reverse_charge_enabled)
        self.assertEqual(row.effective_from, date(2026, 1, 1))
        self.assertEqual(row.effective_to, date(2026, 12, 31))

    def test_a_missing_as_of_reads_today(self):
        policy = self._policy(effective_from=date(2026, 12, 1))
        self._rate(policy)
        with mock.patch.object(timezone, "localdate", return_value=date(2026, 12, 17)):
            self.assertEqual(len(effective_policy_rows(currency="INR")), 1)

    def test_the_loader_reads_policy_and_rates_in_one_query(self):
        first = self._policy()
        self._rate(first)
        self._rate(first, tax_kind="sgst")
        second = self._policy(
            code="in-gst-alt", version="2026-05-01", place_of_supply="IN"
        )
        self._rate(second)
        with self.assertNumQueries(1):
            rows = effective_policy_rows(currency="INR", as_of=date(2026, 6, 1))
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(rows[0].rules) + len(rows[1].rules), 3)

    def test_load_policy_passes_as_of_and_regime_through(self):
        policy = self._policy(
            effective_from=date(2026, 1, 1),
            effective_to=date(2026, 6, 1),
            regime="IN-GST",
        )
        self._rate(policy)
        loaded = load_policy(
            place_of_supply="IN-KA", currency="INR", as_of=date(2026, 6, 1)
        )
        self.assertEqual(loaded.code, "in-gst")
        # A later as_of falls outside the row's window: refusal, not a zero.
        with self.assertRaises(TaxRateUnavailable):
            load_policy(
                place_of_supply="IN-KA", currency="INR", as_of=date(2026, 12, 17)
            )
        # The regime filter is real: asking for another regime refuses.
        with self.assertRaises(TaxRateUnavailable):
            load_policy(
                place_of_supply="IN-KA",
                currency="INR",
                as_of=date(2026, 6, 1),
                regime="EU-VAT",
            )

    def test_a_specific_policy_with_no_rates_refuses_instead_of_falling_back(self):
        generic = self._policy(place_of_supply="", version="generic")
        self._rate(generic)
        self._policy(place_of_supply="IN-KA", version="specific-empty")
        # The specific policy is the answer, and it has no rules: refuse.
        # Silently pricing the generic 18% instead would charge a rate the
        # table did not select.
        with self.assertRaises(TaxRateUnavailable):
            load_policy(place_of_supply="IN-KA", currency="INR", as_of=date(2026, 6, 1))
        # A policy with no rows that is NOT selected does not poison the read.
        loaded = load_policy(
            place_of_supply="IN-MH", currency="INR", as_of=date(2026, 6, 1)
        )
        self.assertEqual(loaded.version, "generic")

    def test_the_most_specific_place_wins_through_the_loader(self):
        country = self._policy(place_of_supply="IN", version="country")
        self._rate(country)
        state = self._policy(place_of_supply="IN-KA", version="state")
        self._rate(state)
        loaded = load_policy(
            place_of_supply="IN-KA", currency="INR", as_of=date(2026, 6, 1)
        )
        self.assertEqual(loaded.version, "state")


class PurityTests(SimpleTestCase):
    def test_quote_tax_needs_no_socket_no_clock_and_no_tax_setting(self):
        with (
            mock.patch.object(socket, "socket", side_effect=AssertionError("network")),
            mock.patch.object(timezone, "now", side_effect=AssertionError("clock")),
            mock.patch.object(
                timezone, "localdate", side_effect=AssertionError("clock")
            ),
            self.settings(TAX_POLICY_ENABLED=False, TAX_REGIME="EU-VAT"),
        ):
            quote = quote_tax(
                policy=_gst_policy(), lines=[_line()], shipping_amount=Decimal("5.00")
            )
        self.assertEqual(quote.tax_total, Decimal("153.30"))

    def test_quote_carries_only_the_order_currency(self):
        quote = quote_tax(
            policy=_gst_policy(), lines=[_line()], shipping_amount=Decimal("5.00")
        )
        self.assertEqual(quote.currency, "INR")
        self.assertTrue(all(isinstance(line, TaxLineQuote) for line in quote.lines))


class ReturnTaxShareTests(SimpleTestCase):
    def _snapshot(self, item_pk, amount, inclusive):
        return type(
            "Snapshot",
            (),
            {
                "order_item_id": item_pk,
                "tax_amount": Decimal(amount),
                "inclusive": inclusive,
            },
        )()

    def _item(self, pk=1, quantity=10):
        return type("Item", (), {"pk": pk, "quantity": quantity})()

    def test_partial_return_takes_the_quantity_share(self):
        snapshot = [self._snapshot(1, "90.00", False)]
        self.assertEqual(
            tax_share_for_return(snapshot, self._item(quantity=10), 3),
            Decimal("27.00"),
        )

    def test_inclusive_tax_is_not_added_again(self):
        snapshot = [self._snapshot(1, "152.54", True)]
        self.assertEqual(
            tax_share_for_return(snapshot, self._item(quantity=10), 3),
            Decimal("0.00"),
        )

    def test_full_return_keeps_the_whole_exact_share(self):
        snapshot = [self._snapshot(1, "90.00", False)]
        self.assertEqual(
            tax_share_for_return(snapshot, self._item(quantity=3), 3),
            Decimal("90.00"),
        )

    def test_another_items_snapshot_is_ignored(self):
        snapshot = [self._snapshot(2, "90.00", False)]
        self.assertEqual(
            tax_share_for_return(snapshot, self._item(pk=1, quantity=3), 1),
            Decimal("0.00"),
        )

    def test_returning_more_than_ordered_refuses(self):
        with self.assertRaises(InvalidTaxInput):
            tax_share_for_return(
                [self._snapshot(1, "90.00", False)], self._item(quantity=3), 4
            )


class BuildPolicyMappingTests(SimpleTestCase):
    """Every field the rate row carries reaches the pure value, and defaults."""

    def _row(self, **overrides):
        values = {
            "code": "in-gst",
            "version": "2026-04-01",
            "currency": "INR",
            "inclusive": True,
            "rules": [
                TaxRule(
                    tax_kind="cgst",
                    rate=Decimal("9"),
                    jurisdiction="IN",
                    inclusive=True,
                    applies_to=frozenset({"merchandise"}),
                    tax_code="standard",
                )
            ],
        }
        values.update(overrides)
        return type("Row", (), values)()

    def _full_row(self):
        return self._row(
            seller_jurisdiction="IN-KA",
            place_of_supply="IN-KA",
            rounding_scope="invoice",
            rounding_mode="half_even",
            discount_basis="after_tax",
            shipping_taxability="always",
            price_display="both",
            reverse_charge_enabled=True,
            regime="IN-GST",
            effective_from=date(2026, 4, 1),
            effective_to=date(2027, 3, 31),
            rules=[
                TaxRule(
                    tax_kind="igst",
                    rate=Decimal("18"),
                    jurisdiction="IN",
                    inclusive=False,
                    applies_to=frozenset({"merchandise", "shipping"}),
                    tax_code="luxury",
                    reverse_charge=True,
                    exempt=True,
                    exemption_reason="why",
                    hsn_code="3304",
                )
            ],
        )

    def test_every_field_of_a_full_row_is_mapped(self):
        policy = build_policy(self._full_row())
        self.assertEqual(policy.code, "in-gst")
        self.assertEqual(policy.version, "2026-04-01")
        self.assertEqual(policy.seller_jurisdiction, "IN-KA")
        self.assertEqual(policy.place_of_supply, "IN-KA")
        self.assertEqual(policy.currency, "INR")
        self.assertTrue(policy.inclusive)
        self.assertEqual(
            policy.rounding, RoundingPolicy(scope="invoice", mode="half_even")
        )
        self.assertEqual(policy.discount_basis, "after_tax")
        self.assertEqual(policy.shipping_taxability, "always")
        self.assertEqual(policy.price_display, "both")
        self.assertTrue(policy.reverse_charge_enabled)
        self.assertEqual(policy.regime, "IN-GST")
        rule = policy.rules[0]
        self.assertEqual(rule.tax_kind, "igst")
        self.assertEqual(rule.rate, Decimal("18"))
        self.assertEqual(rule.jurisdiction, "IN")
        # The policy decides; a rate row has no say.
        self.assertTrue(rule.inclusive)
        self.assertEqual(rule.applies_to, frozenset({"merchandise", "shipping"}))
        self.assertEqual(rule.tax_code, "luxury")
        self.assertTrue(rule.reverse_charge)
        self.assertTrue(rule.exempt)
        self.assertEqual(rule.exemption_reason, "why")
        self.assertEqual(rule.hsn_code, "3304")

    def test_a_minimal_row_takes_the_documented_defaults(self):
        policy = build_policy(self._row())
        self.assertEqual(policy.seller_jurisdiction, "")
        self.assertEqual(policy.place_of_supply, "")
        self.assertEqual(policy.rounding, RoundingPolicy(scope="line", mode="half_up"))
        self.assertEqual(policy.discount_basis, "before_tax")
        self.assertEqual(policy.shipping_taxability, "same_as_dominant_line")
        self.assertEqual(policy.price_display, "inclusive")
        self.assertFalse(policy.reverse_charge_enabled)
        self.assertEqual(policy.regime, "")

    def test_version_is_stringified_and_booleans_are_real_bools(self):
        policy = build_policy(
            self._row(version=7, inclusive=1, reverse_charge_enabled=1)
        )
        self.assertEqual(policy.version, "7")
        self.assertIs(policy.inclusive, True)
        self.assertIs(policy.reverse_charge_enabled, True)

    def test_a_row_without_rules_refuses_instead_of_crashing(self):
        row = type(
            "Row",
            (),
            {"code": "x", "version": "1", "currency": "INR", "inclusive": True},
        )()
        with self.assertRaises(TaxRateUnavailable):
            build_policy(row)


class SelectPolicyBoundaryTests(SimpleTestCase):
    def _row(self, **overrides):
        values = {
            "code": "in-gst",
            "version": "2026-04-01",
            "currency": "INR",
            "place_of_supply": "IN",
            "effective_from": date(2026, 4, 1),
            "effective_to": None,
            "inclusive": True,
            "rounding_scope": "line",
            "rounding_mode": "half_up",
            "discount_basis": "before_tax",
            "shipping_taxability": "same_as_dominant_line",
            "price_display": "inclusive",
            "reverse_charge_enabled": False,
            "regime": "IN-GST",
            "rules": [TaxRule("cgst", Decimal("9"), "IN", True)],
        }
        values.update(overrides)
        return type("Row", (), values)()

    def test_the_effective_window_is_inclusive_on_both_ends(self):
        row = self._row(effective_from=date(2026, 4, 1), effective_to=date(2026, 6, 1))
        for as_of in (date(2026, 4, 1), date(2026, 6, 1)):
            policy = select_policy(
                place_of_supply="IN-KA", currency="INR", as_of=as_of, rates=[row]
            )
            self.assertEqual(policy.code, "in-gst")
        for as_of in (date(2026, 3, 31), date(2026, 6, 2)):
            with self.assertRaises(TaxRateUnavailable):
                select_policy(
                    place_of_supply="IN-KA", currency="INR", as_of=as_of, rates=[row]
                )

    def test_a_blank_policy_place_is_the_anywhere_wildcard(self):
        policy = select_policy(
            place_of_supply="DE-BE",
            currency="INR",
            as_of=date(2026, 6, 1),
            rates=[self._row(place_of_supply="")],
        )
        self.assertEqual(policy.code, "in-gst")

    def test_a_place_prefix_must_end_at_a_segment_boundary(self):
        with self.assertRaises(TaxRateUnavailable):
            select_policy(
                place_of_supply="INN",
                currency="INR",
                as_of=date(2026, 6, 1),
                rates=[self._row(place_of_supply="IN")],
            )
        with self.assertRaises(TaxRateUnavailable):
            select_policy(
                place_of_supply="IN",
                currency="INR",
                as_of=date(2026, 6, 1),
                rates=[self._row(place_of_supply="IN-KA")],
            )

    def test_currency_matching_is_case_insensitive(self):
        policy = select_policy(
            place_of_supply="IN-KA",
            currency="inr",
            as_of=date(2026, 6, 1),
            rates=[self._row(currency="INR")],
        )
        self.assertEqual(policy.currency, "INR")

    def test_a_row_without_dates_is_always_effective(self):
        row = type(
            "Row",
            (),
            {
                "code": "x",
                "version": "1",
                "currency": "INR",
                "place_of_supply": "",
                "inclusive": True,
                "rules": [TaxRule("vat", Decimal("19"), "DE", True)],
            },
        )()
        policy = select_policy(
            place_of_supply="IN-KA",
            currency="INR",
            as_of=date(2026, 6, 1),
            rates=[row],
        )
        self.assertEqual(policy.code, "x")

    def test_the_version_string_does_not_break_a_tie(self):
        old = self._row(version="2026-01-01")
        new = self._row(version="2026-04-01")
        with self.assertRaisesMessage(TaxRateUnavailable, "overlapping"):
            select_policy(
                place_of_supply="IN-KA",
                currency="INR",
                as_of=date(2026, 6, 1),
                rates=[new, old],
            )


class QuoteBoundaryTests(SimpleTestCase):
    def _policy(self, rules, **overrides):
        values = {
            "code": "p",
            "version": "1",
            "seller_jurisdiction": "",
            "place_of_supply": "",
            "currency": "INR",
            "inclusive": False,
            "rules": tuple(rules),
        }
        values.update(overrides)
        return TaxPolicy(**values)

    def test_a_zero_quantity_line_is_priced_at_zero_not_refused(self):
        quote = quote_tax(
            policy=self._policy([TaxRule("t", Decimal("18"), "IN", False)]),
            lines=[_line(quantity=0)],
            shipping_amount=0,
        )
        self.assertEqual(quote.tax_total, Decimal("0.00"))
        self.assertEqual(quote.payable_total, Decimal("0.00"))

    def test_a_negative_quantity_refuses(self):
        with self.assertRaises(InvalidTaxInput):
            quote_tax(
                policy=self._policy([TaxRule("t", Decimal("18"), "IN", False)]),
                lines=[_line(quantity=-1)],
                shipping_amount=0,
            )

    def test_a_negative_price_refuses(self):
        with self.assertRaises(InvalidTaxInput):
            quote_tax(
                policy=self._policy([TaxRule("t", Decimal("18"), "IN", False)]),
                lines=[_line(price="-1.00")],
                shipping_amount=0,
            )

    def test_a_negative_shipping_charge_refuses(self):
        with self.assertRaises(InvalidTaxInput):
            quote_tax(
                policy=self._policy([TaxRule("t", Decimal("18"), "IN", False)]),
                lines=[_line()],
                shipping_amount=Decimal("-1.00"),
            )

    def test_a_discount_equal_to_the_gross_is_allowed(self):
        line = TaxableLine(
            key="a",
            tax_code="standard",
            unit_price=Decimal("10.00"),
            quantity=1,
            discount_share=Decimal("10.00"),
        )
        quote = quote_tax(
            policy=self._policy([TaxRule("t", Decimal("18"), "IN", False)]),
            lines=[line],
            shipping_amount=0,
        )
        self.assertEqual(quote.tax_total, Decimal("0.00"))

    def test_a_rule_that_does_not_target_merchandise_cannot_price_a_line(self):
        with self.assertRaises(NoMatchingTaxRule):
            quote_tax(
                policy=self._policy(
                    [
                        TaxRule(
                            "t",
                            Decimal("18"),
                            "IN",
                            False,
                            applies_to=frozenset({"shipping"}),
                        )
                    ]
                ),
                lines=[_line()],
                shipping_amount=0,
            )

    def test_shipping_only_order_prices_the_shipping_rule(self):
        quote = quote_tax(
            policy=self._policy(
                [
                    TaxRule(
                        "t",
                        Decimal("18"),
                        "IN",
                        True,
                        applies_to=frozenset({"shipping"}),
                    )
                ]
            ),
            lines=[],
            shipping_amount=Decimal("118.00"),
        )
        self.assertEqual(len(quote.lines), 1)
        self.assertTrue(quote.lines[0].is_shipping)
        self.assertEqual(quote.lines[0].line_key, "")
        self.assertEqual(quote.lines[0].amount, Decimal("18.00"))
        self.assertEqual(quote.shipping_tax, Decimal("18.00"))

    def test_a_small_shipping_charge_still_gets_its_tax_line(self):
        quote = quote_tax(
            policy=self._policy(
                [
                    TaxRule(
                        "t",
                        Decimal("18"),
                        "IN",
                        True,
                        applies_to=frozenset({"merchandise", "shipping"}),
                    )
                ]
            ),
            lines=[_line(price="1.00")],
            shipping_amount=Decimal("0.50"),
        )
        shipping = [line for line in quote.lines if line.is_shipping]
        self.assertEqual(len(shipping), 1)
        self.assertEqual(shipping[0].amount, Decimal("0.08"))

    def test_hsn_specific_shipping_rule_beats_the_generic_one(self):
        policy = self._policy(
            [
                TaxRule(
                    "t",
                    Decimal("18"),
                    "IN",
                    True,
                    applies_to=frozenset({"merchandise", "shipping"}),
                ),
                TaxRule(
                    "t",
                    Decimal("5"),
                    "IN",
                    True,
                    applies_to=frozenset({"shipping"}),
                    hsn_code="3304",
                ),
            ]
        )
        quote = quote_tax(
            policy=policy,
            lines=[_line(price="1000.00", hsn="33049910")],
            shipping_amount=Decimal("105.00"),
        )
        shipping = [line for line in quote.lines if line.is_shipping]
        self.assertEqual(shipping[0].amount, Decimal("5.00"))

    def test_exempt_alongside_a_taxable_component_only_zeroes_itself(self):
        policy = self._policy(
            [
                TaxRule(
                    "exempt",
                    Decimal("18"),
                    "IN",
                    True,
                    exempt=True,
                    exemption_reason="r",
                ),
                TaxRule("cgst", Decimal("9"), "IN", True),
            ]
        )
        quote = quote_tax(
            policy=policy, lines=[_line(price="109.00")], shipping_amount=0
        )
        by_kind = {line.tax_kind: line.amount for line in quote.lines}
        self.assertEqual(by_kind["exempt"], Decimal("0.00"))
        self.assertEqual(by_kind["cgst"], Decimal("9.00"))

    def test_reverse_charge_alongside_a_taxable_component_only_zeroes_itself(self):
        policy = self._policy(
            [
                TaxRule("reverse", Decimal("18"), "IN", True, reverse_charge=True),
                TaxRule("cgst", Decimal("9"), "IN", True),
            ],
            reverse_charge_enabled=True,
        )
        quote = quote_tax(
            policy=policy, lines=[_line(price="109.00")], shipping_amount=0
        )
        by_kind = {line.tax_kind: line.amount for line in quote.lines}
        self.assertEqual(by_kind["reverse"], Decimal("0.00"))
        self.assertEqual(by_kind["cgst"], Decimal("9.00"))

    def test_mixed_inclusive_and_exclusive_components_add_only_the_exclusive(self):
        policy = self._policy(
            [
                TaxRule("inc", Decimal("9"), "IN", True),
                TaxRule("exc", Decimal("5"), "IN", False),
            ]
        )
        quote = quote_tax(
            policy=policy, lines=[_line(price="1000.00")], shipping_amount=0
        )
        by_kind = {line.tax_kind: line.amount for line in quote.lines}
        self.assertEqual(by_kind["inc"], Decimal("82.57"))
        self.assertEqual(by_kind["exc"], Decimal("50.00"))
        self.assertEqual(quote.payable_total, Decimal("1050.00"))


class RoundingCurrencyTests(SimpleTestCase):
    """A currency's own exponent drives the quantum, not a hardcoded 2 dp."""

    def _policy(self, currency="JPY", mode="half_up", scope="line"):
        return TaxPolicy(
            code="j",
            version="1",
            seller_jurisdiction="",
            place_of_supply="",
            currency=currency,
            inclusive=False,
            rules=(TaxRule("t", Decimal("10"), "JP", False),),
            rounding=RoundingPolicy(scope=scope, mode=mode),
        )

    def test_half_up_quantizes_to_the_currency_minor_unit(self):
        quote = quote_tax(
            policy=self._policy(mode="half_up"),
            lines=[_line(price="1025.00")],
            shipping_amount=0,
        )
        # 10% of 1025 = 102.5 -> 103 whole yen, not 102.50.
        self.assertEqual(quote.tax_total, Decimal("103"))

    def test_half_even_quantizes_to_the_currency_minor_unit(self):
        quote = quote_tax(
            policy=self._policy(mode="half_even"),
            lines=[_line(price="1025.00")],
            shipping_amount=0,
        )
        # 102.5 -> the even neighbour 102, not 102.50.
        self.assertEqual(quote.tax_total, Decimal("102"))

    def test_the_residual_is_one_currency_unit(self):
        policy = self._policy(currency="JPY")
        lines = [_line(key="a", price="4.00"), _line(key="b", price="4.00")]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=0)
        # exact 0.4 + 0.4 -> target 1 yen; each rounds to 0 and the residual
        # goes to the largest (tie -> smallest key).
        self.assertEqual(_amounts(quote), [Decimal("1"), Decimal("0")])

    def test_discount_allocation_uses_the_currency_unit(self):
        lines = [_line(key="a", price="100.00"), _line(key="b", price="100.00")]
        shares = allocate_discount(lines, Decimal("1"), currency="JPY")
        self.assertEqual(shares, {"a": Decimal("1"), "b": Decimal("0")})


class ReconcileDistributionTests(SimpleTestCase):
    def _policy(self, scope="line"):
        return TaxPolicy(
            code="r",
            version="1",
            seller_jurisdiction="",
            place_of_supply="",
            currency="INR",
            inclusive=False,
            rules=(TaxRule("t", Decimal("0.1"), "IN", False),),
            rounding=RoundingPolicy(scope=scope, mode="half_up"),
        )

    def test_multiple_residual_quanta_go_round_robin_from_the_largest(self):
        lines = [_line(key=chr(ord("a") + i), price="4.00") for i in range(9)]
        quote = quote_tax(policy=self._policy(), lines=lines, shipping_amount=0)
        # exact 0.004 each -> total 0.036 -> 0.04; four paise to a, b, c, d.
        self.assertEqual(
            _amounts(quote),
            [Decimal("0.01")] * 4 + [Decimal("0.00")] * 5,
        )

    def test_invoice_scope_ranks_by_remainder_not_by_key(self):
        lines = [
            _line(key="a", price="4.00"),
            _line(key="b", price="5.00"),
            _line(key="c", price="6.00"),
        ]
        quote = quote_tax(
            policy=self._policy("invoice"), lines=lines, shipping_amount=0
        )
        # exact .004/.005/.006 -> target .02; the two largest remainders are c, b.
        self.assertEqual(
            _amounts(quote),
            [Decimal("0.00"), Decimal("0.01"), Decimal("0.01")],
        )


class DiscountBoundaryTests(SimpleTestCase):
    def test_zero_gross_with_zero_discount_is_all_zero(self):
        lines = [_line(key="a", price="0.00", quantity=2)]
        self.assertEqual(
            allocate_discount(lines, Decimal("0"), currency="INR"),
            {"a": Decimal("0.00")},
        )

    def test_zero_gross_with_a_discount_refuses(self):
        lines = [_line(key="a", price="0.00")]
        with self.assertRaises(InvalidTaxInput):
            allocate_discount(lines, Decimal("0.01"), currency="INR")

    def test_zero_gross_with_a_one_unit_discount_refuses_too(self):
        lines = [_line(key="a", price="0.00")]
        with self.assertRaises(InvalidTaxInput):
            allocate_discount(lines, Decimal("1.00"), currency="INR")

    def test_one_rupee_gross_is_still_allocatable(self):
        shares = allocate_discount(
            [_line(key="a", price="1.00")], Decimal("0.50"), currency="INR"
        )
        self.assertEqual(shares, {"a": Decimal("0.50")})

    def test_a_full_discount_is_allowed(self):
        shares = allocate_discount(
            [_line(key="a", price="10.00")], Decimal("10.00"), currency="INR"
        )
        self.assertEqual(shares, {"a": Decimal("10.00")})

    def test_a_discount_above_the_gross_refuses(self):
        with self.assertRaisesRegex(InvalidTaxInput, "exceeds"):
            allocate_discount(
                [_line(key="a", price="10.00")], Decimal("10.01"), currency="INR"
            )

    def test_a_fraction_of_a_minor_unit_refuses(self):
        with self.assertRaisesRegex(InvalidTaxInput, "minor units"):
            allocate_discount(
                [_line(key="a", price="10.00")], Decimal("0.001"), currency="INR"
            )

    def test_the_remainder_goes_to_the_largest_fraction(self):
        lines = [
            _line(key="a", price="1.00"),
            _line(key="b", price="2.00"),
            _line(key="c", price="3.00"),
        ]
        shares = allocate_discount(lines, Decimal("0.02"), currency="INR")
        self.assertEqual(
            shares,
            {"a": Decimal("0.00"), "b": Decimal("0.01"), "c": Decimal("0.01")},
        )

    def test_a_negative_discount_refuses(self):
        with self.assertRaisesRegex(InvalidTaxInput, "negative"):
            allocate_discount([_line()], Decimal("-0.01"), currency="INR")


class QuoteMetadataTests(SimpleTestCase):
    def test_a_zero_price_line_is_allowed(self):
        quote = quote_tax(
            policy=_gst_policy(), lines=[_line(price="0.00")], shipping_amount=0
        )
        self.assertEqual(quote.tax_total, Decimal("0.00"))

    def test_a_line_quote_snapshots_its_metadata(self):
        policy = _gst_policy(
            rules=(
                TaxRule(
                    "cgst",
                    Decimal("9"),
                    "IN-KA",
                    True,
                    tax_code="luxury",
                    applies_to=frozenset({"merchandise", "shipping"}),
                ),
            )
        )
        quote = quote_tax(
            policy=policy,
            lines=[_line(price="109.00", tax_code="luxury", hsn="3304")],
            shipping_amount=Decimal("109.00"),
        )
        line = [q for q in quote.lines if not q.is_shipping][0]
        self.assertEqual(line.tax_code, "luxury")
        self.assertEqual(line.hsn_code, "3304")
        self.assertEqual(line.jurisdiction, "IN-KA")
        self.assertEqual(line.exemption_reason, "")
        self.assertFalse(line.reverse_charge)
        shipping = [q for q in quote.lines if q.is_shipping][0]
        self.assertEqual(shipping.hsn_code, "")

    def test_reverse_charge_on_shipping_is_zero_and_flagged(self):
        policy = _vat_policy(
            reverse_charge_enabled=True,
            rules=(
                TaxRule(
                    "vat",
                    Decimal("19"),
                    "DE",
                    True,
                    applies_to=frozenset({"merchandise", "shipping"}),
                    reverse_charge=True,
                ),
            ),
        )
        quote = quote_tax(
            policy=policy,
            lines=[_line(price="100.00")],
            shipping_amount=Decimal("10.00"),
        )
        shipping = [q for q in quote.lines if q.is_shipping][0]
        self.assertEqual(shipping.amount, Decimal("0.00"))
        self.assertTrue(shipping.reverse_charge)
        # Persisted behaviour, not just a flag: the snapshot stores the note.
        self.assertEqual(shipping.exemption_reason, "reverse charge")

    def test_the_base_is_quantized_to_the_policy_currency(self):
        policy = TaxPolicy(
            code="j",
            version="1",
            seller_jurisdiction="",
            place_of_supply="",
            currency="JPY",
            inclusive=False,
            rules=(TaxRule("t", Decimal("10"), "JP", False),),
        )
        quote = quote_tax(
            policy=policy, lines=[_line(price="100.50")], shipping_amount=0
        )
        # 100.50 is not a whole yen; the stored base quantizes to 100.
        self.assertEqual(quote.lines[0].base, Decimal("100"))


class SelectPolicyScanTests(SimpleTestCase):
    def _row(self, **overrides):
        values = {
            "code": "in-gst",
            "version": "2026-04-01",
            "currency": "INR",
            "place_of_supply": "IN",
            "effective_from": date(2026, 4, 1),
            "effective_to": None,
            "inclusive": True,
            "rounding_scope": "line",
            "rounding_mode": "half_up",
            "discount_basis": "before_tax",
            "shipping_taxability": "same_as_dominant_line",
            "price_display": "inclusive",
            "reverse_charge_enabled": False,
            "regime": "IN-GST",
            "rules": [TaxRule("cgst", Decimal("9"), "IN", True)],
        }
        values.update(overrides)
        return type("Row", (), values)()

    def test_a_skipped_row_never_stops_the_scan(self):
        rates = [
            self._row(version="expired", effective_to=date(2025, 1, 1)),
            self._row(version="foreign", currency="EUR"),
            self._row(version="wrong-place", place_of_supply="US"),
            self._row(version="valid"),
        ]
        policy = select_policy(
            place_of_supply="IN-KA",
            currency="INR",
            as_of=date(2026, 6, 1),
            rates=rates,
        )
        self.assertEqual(policy.version, "valid")

    def test_a_bare_row_uses_empty_defaults(self):
        bare = type(
            "Row",
            (),
            {
                "code": "x",
                "currency": "INR",
                "inclusive": True,
                "rules": [TaxRule("vat", Decimal("19"), "DE", True)],
            },
        )()
        valid = self._row(version="2026")
        policy = select_policy(
            place_of_supply="IN-KA",
            currency="INR",
            as_of=date(2026, 6, 1),
            rates=[bare, valid],
        )
        # The version-less row sorts as "" (never "None"), so the versioned
        # row wins; reading it never touches a missing attribute.
        self.assertEqual(policy.version, "2026")

    def test_no_policy_error_names_the_place(self):
        with self.assertRaisesRegex(TaxRateUnavailable, "IN-KA"):
            select_policy(
                place_of_supply="IN-KA",
                currency="INR",
                as_of=date(2026, 6, 1),
                rates=[],
            )


class PlaceOfSupplyBoundaryTests(SimpleTestCase):
    def test_country_only_destination_uses_the_country(self):
        place = resolve_place_of_supply(
            TaxDestination(country="IN"), seller_jurisdiction="", lines=[_line()]
        )
        self.assertEqual(place, "IN")

    def test_region_only_destination_uses_the_region(self):
        place = resolve_place_of_supply(
            TaxDestination(region="KA"), seller_jurisdiction="", lines=[_line()]
        )
        self.assertEqual(place, "KA")

    def test_a_line_without_a_kind_is_goods(self):
        from types import SimpleNamespace

        place = resolve_place_of_supply(
            TaxDestination(country="IN", region="KA"),
            seller_jurisdiction="",
            lines=[SimpleNamespace()],
            customer_tax_id="DE1",
            customer_jurisdiction="DE-BE",
        )
        self.assertEqual(place, "IN-KA")

    def test_a_b2b_registration_does_not_override_a_goods_supply(self):
        place = resolve_place_of_supply(
            TaxDestination(country="IN", region="KA"),
            seller_jurisdiction="",
            lines=[_line()],
            customer_tax_id="DE1",
            customer_jurisdiction="DE-BE",
        )
        self.assertEqual(place, "IN-KA")


class ReturnTaxShareBoundaryTests(SimpleTestCase):
    def _snapshot(self, item_pk, amount, inclusive=False):
        return type(
            "Snapshot",
            (),
            {
                "order_item_id": item_pk,
                "tax_amount": Decimal(amount),
                "inclusive": inclusive,
            },
        )()

    def _item(self, pk=1, quantity=2):
        return type("Item", (), {"pk": pk, "quantity": quantity})()

    def test_quantity_one_is_valid(self):
        self.assertEqual(
            tax_share_for_return(
                [self._snapshot(1, "9.00")], self._item(quantity=1), 1
            ),
            Decimal("9.00"),
        )

    def test_zero_returned_quantity_is_zero(self):
        self.assertEqual(
            tax_share_for_return(
                [self._snapshot(1, "9.00")], self._item(quantity=2), 0
            ),
            Decimal("0.00"),
        )

    def test_a_one_unit_tax_is_prorated(self):
        self.assertEqual(
            tax_share_for_return(
                [self._snapshot(1, "1.00")], self._item(quantity=2), 1
            ),
            Decimal("0.50"),
        )

    def test_a_zero_quantity_item_refuses(self):
        with self.assertRaises(InvalidTaxInput):
            tax_share_for_return(
                [self._snapshot(1, "10.00")], self._item(quantity=0), 0
            )


class MutationPinTests(SimpleTestCase):
    """Literal pins for branches the gate's survivor list named."""

    def _policy(self, rules, *, scope="line", discount_basis="before_tax"):
        return TaxPolicy(
            code="pin",
            version="1",
            seller_jurisdiction="",
            place_of_supply="",
            currency="INR",
            inclusive=False,
            rules=tuple(rules),
            rounding=RoundingPolicy(scope=scope, mode="half_up"),
            discount_basis=discount_basis,
        )

    def test_overlapping_hsn_prefixes_use_only_the_most_specific(self):
        policy = self._policy(
            [
                TaxRule("gst", Decimal("5"), "IN", True, hsn_code="33"),
                TaxRule("gst", Decimal("18"), "IN", True, hsn_code="3304"),
            ]
        )
        quote = quote_tax(
            policy=policy,
            lines=[_line(price="118.00", hsn="33049910")],
            shipping_amount=0,
        )
        # Only the class rate applies: 18%, never 5+18.
        self.assertEqual(_amounts(quote, "gst"), [Decimal("18.00")])
        # A chapter-only match still prices at the chapter rate.
        quote = quote_tax(
            policy=policy, lines=[_line(price="105.00", hsn="3399")], shipping_amount=0
        )
        self.assertEqual(_amounts(quote, "gst"), [Decimal("5.00")])

    def test_specificity_is_per_component(self):
        policy = self._policy(
            [
                TaxRule("cgst", Decimal("9"), "IN", True, hsn_code="3304"),
                TaxRule("cgst", Decimal("5"), "IN", True, hsn_code="33"),
                TaxRule("sgst", Decimal("9"), "IN", True),
            ]
        )
        quote = quote_tax(
            policy=policy,
            lines=[_line(price="118.00", hsn="33049910")],
            shipping_amount=0,
        )
        amounts = {q.tax_kind: q.amount for q in quote.lines}
        # CGST: only the 3304 row (9%), not 9+5. SGST: its generic row stays.
        self.assertEqual(amounts["cgst"], Decimal("9.00"))
        self.assertEqual(amounts["sgst"], Decimal("9.00"))

    def test_an_hsn_rule_does_not_match_a_line_without_an_hsn(self):
        with self.assertRaises(NoMatchingTaxRule):
            quote_tax(
                policy=self._policy(
                    [TaxRule("gst", Decimal("18"), "IN", True, hsn_code="3304")]
                ),
                lines=[_line(hsn="")],
                shipping_amount=0,
            )

    def test_a_shipping_rule_with_a_non_matching_hsn_does_not_apply(self):
        # The merchandise rule must price the line, or the refusal would come
        # from the line and never exercise the shipping selector.
        policy = self._policy(
            [
                TaxRule("gst", Decimal("18"), "IN", True),
                TaxRule(
                    "gst",
                    Decimal("18"),
                    "IN",
                    True,
                    applies_to=frozenset({"shipping"}),
                    hsn_code="9999",
                ),
            ]
        )
        with self.assertRaises(NoMatchingTaxRule):
            quote_tax(
                policy=policy,
                lines=[_line(hsn="3304")],
                shipping_amount=Decimal("10.00"),
            )
        # Control: the same policy prices when the shipping HSN matches.
        quote = quote_tax(
            policy=policy,
            lines=[_line(hsn="9999")],
            shipping_amount=Decimal("10.00"),
        )
        self.assertEqual(quote.shipping_tax, Decimal("1.53"))

    def test_a_rule_that_does_not_target_merchandise_is_not_a_line_rule(self):
        with self.assertRaises(NoMatchingTaxRule):
            quote_tax(
                policy=self._policy(
                    [
                        TaxRule(
                            "gst",
                            Decimal("18"),
                            "IN",
                            True,
                            applies_to=frozenset({"shipping"}),
                        )
                    ]
                ),
                lines=[_line()],
                shipping_amount=0,
            )

    def test_residual_never_takes_a_line_below_zero(self):
        # a rounds to 0.01, b to 0.01; the group total is 0.01, so one paisa
        # must come off: the largest base (a) lands exactly on zero, not below.
        policy = self._policy(
            [
                TaxRule("t", Decimal("0.6"), "IN", False, tax_code="one"),
                TaxRule("t", Decimal("0.6"), "IN", False, tax_code="two"),
            ]
        )
        lines = [
            _line(key="a", price="1.00", tax_code="one"),
            _line(key="b", price="1.00", tax_code="two"),
        ]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=0)
        self.assertEqual(_amounts(quote), [Decimal("0.00"), Decimal("0.01")])

    def test_negative_residual_skips_a_line_already_at_zero(self):
        # First ranked line rounds to 0, second to 0.01; the total is 0.01, so
        # the second keeps it and the zero line is skipped, never negative.
        policy = self._policy(
            [
                TaxRule("t", Decimal("0.4"), "IN", False, tax_code="one"),
                TaxRule("t", Decimal("0.6"), "IN", False, tax_code="two"),
            ]
        )
        lines = [
            _line(key="z", price="1.00", tax_code="one"),
            _line(key="a", price="1.00", tax_code="two"),
        ]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=0)
        self.assertEqual(_amounts(quote), [Decimal("0.00"), Decimal("0.01")])

    def test_rank_tiebreak_is_by_key_not_input_order(self):
        policy = self._policy([TaxRule("t", Decimal("0.4"), "IN", False)])
        lines = [
            _line(key="c", price="1.00"),
            _line(key="a", price="1.00"),
            _line(key="b", price="1.00"),
        ]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=0)
        # exact .004 each -> total .012 -> .01; one paisa, to key "a".
        self.assertEqual(
            dict(zip([q.line_key for q in quote.lines], _amounts(quote), strict=True)),
            {"c": Decimal("0.00"), "a": Decimal("0.01"), "b": Decimal("0.00")},
        )

    def test_residual_ranking_uses_the_base_not_the_exact_amount(self):
        # Bases order z > a; exact amounts tie (.496 each). One paisa is
        # taken off the largest BASE, so z drops to .49, not a.
        policy = self._policy(
            [
                TaxRule("t", Decimal("0.496"), "IN", False, tax_code="one"),
                TaxRule("t", Decimal("4.96"), "IN", False, tax_code="two"),
            ]
        )
        lines = [
            _line(key="z", price="100.00", tax_code="one"),
            _line(key="a", price="10.00", tax_code="two"),
        ]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=0)
        self.assertEqual(
            {q.line_key: q.amount for q in quote.lines},
            {"z": Decimal("0.49"), "a": Decimal("0.50")},
        )

    def test_invoice_scope_units_never_overrun_the_ranked_list(self):
        # Two entries, target above both floors: exactly two quanta are placed.
        policy = self._policy(
            [TaxRule("t", Decimal("0.9"), "IN", False)], scope="invoice"
        )
        lines = [_line(key="a", price="1.00"), _line(key="b", price="1.00")]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=0)
        self.assertEqual(_amounts(quote), [Decimal("0.01"), Decimal("0.01")])

    def test_select_policy_scans_past_a_future_start(self):
        row = type(
            "Row",
            (),
            {
                "code": "future",
                "version": "1",
                "currency": "INR",
                "place_of_supply": "",
                "effective_from": date(2027, 1, 1),
                "inclusive": True,
                "rules": [TaxRule("vat", Decimal("19"), "DE", True)],
            },
        )()
        valid = type(
            "Row",
            (),
            {
                "code": "valid",
                "version": "1",
                "currency": "INR",
                "place_of_supply": "",
                "effective_from": date(2026, 1, 1),
                "inclusive": True,
                "rules": [TaxRule("vat", Decimal("19"), "DE", True)],
            },
        )()
        policy = select_policy(
            place_of_supply="IN-KA",
            currency="INR",
            as_of=date(2026, 6, 1),
            rates=[row, valid],
        )
        self.assertEqual(policy.code, "valid")

    def test_a_versionless_row_still_overlaps(self):
        bare = type(
            "Row",
            (),
            {
                "code": "bare",
                "currency": "INR",
                "inclusive": True,
                "rules": [TaxRule("vat", Decimal("19"), "DE", True)],
            },
        )()
        versioned = type(
            "Row",
            (),
            {
                "code": "versioned",
                "version": "2026",
                "currency": "INR",
                "place_of_supply": "",
                "effective_from": date(2026, 1, 1),
                "inclusive": True,
                "rules": [TaxRule("vat", Decimal("19"), "DE", True)],
            },
        )()
        with self.assertRaisesMessage(TaxRateUnavailable, "bare/, versioned/2026"):
            select_policy(
                place_of_supply="IN-KA",
                currency="INR",
                as_of=date(2026, 6, 1),
                rates=[bare, versioned],
            )


class GateFindingTests(SimpleTestCase):
    """Root-fix pins for the Devin findings on #353."""

    def _policy(self, rules):
        return TaxPolicy(
            code="gate",
            version="1",
            seller_jurisdiction="",
            place_of_supply="",
            currency="INR",
            inclusive=False,
            rules=tuple(rules),
            rounding=RoundingPolicy(scope="line", mode="half_up"),
        )

    def test_hsn_override_is_per_component(self):
        # CGST has chapter 3304 and subheading 330499 rows, SGST only generic.
        policy = self._policy(
            [
                TaxRule("cgst", Decimal("9"), "IN", True, hsn_code="3304"),
                TaxRule("cgst", Decimal("6"), "IN", True, hsn_code="330499"),
                TaxRule("sgst", Decimal("9"), "IN", True),
            ]
        )
        quote = quote_tax(
            policy=policy,
            lines=[_line(price="1000.00", hsn="33049910")],
            shipping_amount=0,
        )
        amounts = {q.tax_kind: q.amount for q in quote.lines}
        # CGST takes ONLY the most specific prefix (6%), and the generic SGST
        # component is not dropped by the CGST override.
        self.assertEqual(amounts["cgst"], Decimal("52.17"))
        self.assertEqual(amounts["sgst"], Decimal("78.26"))

    def test_residual_never_lands_on_an_exempt_component(self):
        policy = self._policy(
            [
                TaxRule("gst", Decimal("18"), "IN", False),
                TaxRule(
                    "gst",
                    Decimal("0"),
                    "IN",
                    False,
                    tax_code="exempt",
                    exempt=True,
                    exemption_reason="exempt",
                ),
            ]
        )
        lines = [
            _line(key="a", price="3.02"),
            _line(key="b", price="3.02"),
            _line(key="exempt", price="100.00", tax_code="exempt"),
        ]
        quote = quote_tax(policy=policy, lines=lines, shipping_amount=0)
        exempt = [q for q in quote.lines if q.line_key == "exempt"]
        self.assertEqual([q.amount for q in exempt], [Decimal("0.00")])
        self.assertEqual(
            sum(
                (q.amount for q in quote.lines if q.line_key in {"a", "b"}),
                Decimal("0.00"),
            ),
            Decimal("1.09"),
        )

    def test_tied_policies_refuse(self):
        def row(code):
            return type(
                "Row",
                (),
                {
                    "code": code,
                    "version": "1",
                    "currency": "INR",
                    "place_of_supply": "IN-KA",
                    "effective_from": date(2026, 1, 1),
                    "effective_to": None,
                    "inclusive": True,
                    "rules": [TaxRule("gst", Decimal("18"), "IN", True)],
                },
            )()

        with self.assertRaisesRegex(TaxRateUnavailable, "ambiguous"):
            select_policy(
                place_of_supply="IN-KA",
                currency="INR",
                as_of=date(2026, 6, 1),
                rates=[row("five"), row("eighteen")],
            )

    def test_gst_region_normalisation_maps_names_and_keeps_codes(self):
        gst = GSTRegime()
        self.assertEqual(gst.normalise_region("Karnataka"), "KA")
        self.assertEqual(gst.normalise_region(" karnataka "), "KA")
        self.assertEqual(gst.normalise_region("MH"), "MH")
        self.assertEqual(gst.normalise_region("IN-KA"), "KA")
        self.assertEqual(gst.normalise_region("Atlantis"), "ATLANTIS")
        # A three-letter state name is looked up, not passed through.
        self.assertEqual(gst.normalise_region("GOA"), "GA")
        self.assertEqual(TaxRegime().normalise_region(""), "")
        self.assertEqual(gst.normalise_region(""), "")
        self.assertEqual(TaxRegime().normalise_region("Karnataka"), "Karnataka")

    def test_policy_builder_keeps_every_explicit_option(self):
        gst = GSTRegime()
        rule = standard_rule("cgst", Decimal("9"), "IN")
        policy = gst.build_policy(
            code="x",
            version="2",
            place_of_supply="IN-MH",
            rules=[rule],
            currency="USD",
            inclusive=False,
            rounding=RoundingPolicy(scope="invoice", mode="half_even"),
            seller_jurisdiction="IN-KA",
            discount_basis="after_tax",
            shipping_taxability="never",
            price_display="both",
            reverse_charge_enabled=True,
        )
        self.assertEqual(policy.currency, "USD")
        self.assertFalse(policy.inclusive)
        self.assertEqual(
            policy.rounding, RoundingPolicy(scope="invoice", mode="half_even")
        )
        self.assertEqual(policy.seller_jurisdiction, "IN-KA")
        self.assertEqual(policy.discount_basis, "after_tax")
        self.assertEqual(policy.shipping_taxability, "never")
        self.assertEqual(policy.price_display, "both")
        self.assertTrue(policy.reverse_charge_enabled)

    def test_policy_builder_keeps_an_explicit_price_display(self):
        gst = GSTRegime()
        rule = standard_rule("cgst", Decimal("9"), "IN")
        self.assertEqual(
            gst.build_policy(
                code="x",
                version="1",
                place_of_supply="",
                rules=[rule],
                price_display="both",
            ).price_display,
            "both",
        )
        self.assertEqual(
            gst.build_policy(
                code="x", version="1", place_of_supply="", rules=[rule]
            ).price_display,
            "inclusive",
        )

    def test_policy_builder_passes_the_reverse_charge_option(self):
        policy = VATRegime().build_policy(
            code="x",
            version="1",
            place_of_supply="DE",
            rules=[standard_rule("vat", Decimal("19"), "DE")],
            reverse_charge_enabled=True,
        )
        self.assertTrue(policy.reverse_charge_enabled)

    def test_split_returns_use_the_rounded_cumulative_share(self):
        snapshot = [
            type(
                "Snapshot",
                (),
                {
                    "order_item_id": 1,
                    "tax_amount": Decimal("0.02"),
                    "inclusive": False,
                },
            )()
        ]
        item = type("Item", (), {"pk": 1, "quantity": 3})()
        first = tax_share_for_return(snapshot, item, 1)
        second = tax_share_for_return(snapshot, item, 1, prior_quantity_returned=1)
        third = tax_share_for_return(snapshot, item, 1, prior_quantity_returned=2)
        # Rounding each part independently would pay 0.01 * 3 > 0.02.
        self.assertEqual(
            (first, second, third), (Decimal("0.01"), Decimal("0.00"), Decimal("0.01"))
        )
        self.assertEqual(first + second + third, Decimal("0.02"))

    def test_a_prior_return_beyond_the_ordered_quantity_refuses(self):
        snapshot = [
            type(
                "Snapshot",
                (),
                {
                    "order_item_id": 1,
                    "tax_amount": Decimal("9.00"),
                    "inclusive": False,
                },
            )()
        ]
        item = type("Item", (), {"pk": 1, "quantity": 3})()
        # Prior equal to the ordered quantity is the fully-returned boundary.
        self.assertEqual(
            tax_share_for_return(snapshot, item, 0, prior_quantity_returned=3),
            Decimal("0.00"),
        )
        with self.assertRaises(InvalidTaxInput):
            tax_share_for_return(snapshot, item, 1, prior_quantity_returned=3)
        with self.assertRaises(InvalidTaxInput):
            tax_share_for_return(snapshot, item, 2, prior_quantity_returned=2)


class ReconcileRankTests(SimpleTestCase):
    """Direct pins for the invoice-scope ranking (base vs exact, key tiebreak)."""

    def _rounding(self):
        return RoundingPolicy(scope="invoice", mode="half_up")

    def test_invoice_rank_uses_the_remainder_not_the_signed_exact(self):
        # exact .016 (floor .01, rem .006) and .024 (floor .02, rem .004);
        # target .04, one unit: the larger REMAINDER (a) takes it.
        amounts = _reconcile(
            [
                ("a", Decimal("10.00"), Decimal("0.016")),
                ("b", Decimal("5.00"), Decimal("0.024")),
            ],
            currency="INR",
            rounding=self._rounding(),
        )
        self.assertEqual(amounts, {"a": Decimal("0.02"), "b": Decimal("0.02")})

    def test_invoice_tiebreak_is_the_key_not_the_base(self):
        # Equal remainders (.005): the key decides, not the larger base.
        amounts = _reconcile(
            [
                ("a", Decimal("5.00"), Decimal("0.005")),
                ("b", Decimal("15.00"), Decimal("0.015")),
            ],
            currency="INR",
            rounding=self._rounding(),
        )
        self.assertEqual(amounts, {"a": Decimal("0.01"), "b": Decimal("0.01")})


class TaxPolicyRowTextTests(SimpleTestCase):
    def test_a_policy_names_its_scope(self):
        scoped = TaxPolicyRow(
            code="in-gst", version="1", place_of_supply="IN-KA", currency="INR"
        )
        anywhere = TaxPolicyRow(code="in-gst", version="1", currency="INR")

        self.assertEqual(str(scoped), "in-gst 1 (IN-KA, INR)")
        self.assertEqual(str(anywhere), "in-gst 1 (any place, INR)")

    def test_an_unregistered_regime_is_refused_on_its_field(self):
        with self.assertRaises(ValidationError) as caught:
            TaxPolicyRow(regime="NOPE").clean()

        self.assertEqual(
            caught.exception.message_dict,
            {
                "regime": [
                    "'NOPE' is not a registered tax regime; "
                    "register it in tax.regimes first."
                ]
            },
        )


class TaxRateOverlapErrorTests(TestCase):
    def test_an_overlapping_rate_is_reported_on_applies_to(self):
        policy = TaxPolicyRow.objects.create(
            regime="IN-GST",
            code="in-gst",
            version="1",
            currency="INR",
            effective_from=date(2026, 1, 1),
        )
        first = TaxRate.objects.create(
            policy=policy,
            tax_kind="cgst",
            rate=Decimal("9"),
            applies_to=["merchandise"],
        )
        second = TaxRate(
            policy=policy,
            tax_kind="cgst",
            rate=Decimal("9"),
            applies_to=["merchandise", "shipping"],
        )

        with self.assertRaises(ValidationError) as caught:
            second.clean()

        self.assertEqual(
            caught.exception.message_dict,
            {
                "applies_to": [
                    f"overlaps rate #{first.pk} for the same component on merchandise"
                ]
            },
        )

    def test_every_shared_target_is_named(self):
        policy = TaxPolicyRow.objects.create(
            regime="IN-GST",
            code="in-gst",
            version="1",
            currency="INR",
            effective_from=date(2026, 1, 1),
        )
        fields = {
            "policy": policy,
            "tax_kind": "cgst",
            "rate": Decimal("9"),
            "applies_to": ["shipping", "merchandise"],
        }
        first = TaxRate.objects.create(**fields)

        with self.assertRaises(ValidationError) as caught:
            TaxRate(**fields).clean()

        self.assertEqual(
            caught.exception.message_dict["applies_to"],
            [
                f"overlaps rate #{first.pk} for the same component "
                "on merchandise, shipping"
            ],
        )

    def test_a_case_variant_component_is_the_same_component(self):
        policy = TaxPolicyRow.objects.create(
            regime="IN-GST",
            code="in-gst",
            version="1",
            currency="INR",
            effective_from=date(2026, 1, 1),
        )
        for kind in ("cgst", "CGST"):
            TaxRate.objects.create(
                policy=policy,
                tax_kind=kind,
                rate=Decimal("9"),
                applies_to=["merchandise"],
            )

        with self.assertRaises(ValidationError):
            TaxRate.objects.get(tax_kind="CGST").clean()
        loaded = load_policy(
            place_of_supply="IN", currency="INR", as_of=date(2026, 6, 1)
        )
        with self.assertRaises(TaxRateUnavailable):
            quote_tax(
                policy=loaded,
                lines=(TaxableLine("1", "standard", Decimal("100.00"), 1),),
                shipping_amount=Decimal("0.00"),
            )


class BuildPolicyDefaultTests(SimpleTestCase):
    def test_reverse_charge_is_off_unless_asked_for(self):
        policy = TaxRegime().build_policy(
            code="c",
            version="1",
            place_of_supply="IN",
            rules=[TaxRule("gst", Decimal("18"), "IN", True)],
        )

        self.assertIs(policy.reverse_charge_enabled, False)


class ComponentSpellingTests(SimpleTestCase):
    def test_mixed_case_rows_round_as_one_component(self):
        policy = TaxRegime().build_policy(
            code="c",
            version="1",
            place_of_supply="IN",
            currency="INR",
            inclusive=False,
            rounding=RoundingPolicy(scope="invoice", mode="half_up"),
            rules=[
                TaxRule("GST", Decimal("10"), "IN", False),
                TaxRule("gst", Decimal("10"), "IN", False, hsn_code="33"),
            ],
        )
        quote = quote_tax(
            policy=policy,
            lines=(
                TaxableLine("1", "standard", Decimal("0.05"), 1),
                TaxableLine("2", "standard", Decimal("0.05"), 1, hsn_code="3304"),
            ),
            shipping_amount=Decimal("0.00"),
        )

        self.assertEqual(sum(line.amount for line in quote.lines), Decimal("0.01"))
        self.assertEqual({line.tax_kind for line in quote.lines}, {"gst"})


class UnicodeSpellingTests(TestCase):
    def test_a_casefold_pair_is_refused_on_save(self):
        policy = TaxPolicyRow.objects.create(
            regime="IN-GST",
            code="in-gst",
            version="1",
            currency="INR",
            effective_from=date(2026, 1, 1),
        )
        TaxRate.objects.create(
            policy=policy,
            tax_kind="stra\u00dfe",
            rate=Decimal("9"),
            applies_to=["merchandise"],
        )
        other = TaxRate(
            policy=policy,
            tax_kind="STRASSE",
            rate=Decimal("9"),
            applies_to=["merchandise"],
        )

        with self.assertRaises(ValidationError):
            other.clean()

    def test_a_name_that_outgrows_the_snapshot_column_is_refused(self):
        with self.assertRaises(InvalidTaxInput):
            TaxRule("\u00df" * 21, Decimal("9"), "IN", False)
        self.assertEqual(
            TaxRule("\u00df" * 20, Decimal("9"), "IN", False).tax_kind, "s" * 40
        )

        with self.assertRaises(ValidationError) as caught:
            TaxRate(
                tax_kind="\u00df" * 21,
                rate=Decimal("9"),
                applies_to=["merchandise"],
            ).clean()
        self.assertEqual(list(caught.exception.message_dict), ["tax_kind"])
