"""Property tests for the available-to-sell rules; no database."""

from types import SimpleNamespace

from django.test import SimpleTestCase
from hypothesis import given, settings
from hypothesis import strategies as st

from orders.inventory import (
    StockUnavailable,
    enforce_available,
    required_quantities,
    resolve_demand,
)

# Derandomized: a CI run must not go red on an example the last run never drew.
PROPERTY = settings(derandomize=True, deadline=None, database=None)

counts = st.integers(0, 20)
quantities = st.integers(1, 10)


def _variants(flags_and_stock):
    return [
        SimpleNamespace(pk=pk, product_id=1, is_active=active, stock=stock)
        for pk, (active, stock) in enumerate(flags_and_stock, start=1)
    ]


def _refused(demanded, product, rows, holds):
    try:
        enforce_available(demanded, {1: product}, {1: rows}, holds)
    except StockUnavailable:
        return True
    return False


class DemandProperties(SimpleTestCase):
    @PROPERTY
    @given(
        lines=st.lists(
            st.tuples(st.integers(1, 3), st.none() | st.integers(1, 3), quantities)
        )
    )
    def test_required_quantities_conserves_every_unit(self, lines):
        rows = [
            SimpleNamespace(product_id=p, variant_id=v, quantity=q) for p, v, q in lines
        ]

        required = required_quantities(rows)

        self.assertEqual(sum(required.values()), sum(q for _p, _v, q in lines))
        self.assertEqual(set(required), {(p, v) for p, v, _q in lines})

    @PROPERTY
    @given(
        stocks=st.lists(st.tuples(st.booleans(), counts), min_size=1, max_size=4),
        wanted=quantities,
    )
    def test_a_line_without_a_variant_resolves_to_a_covering_active_one(
        self, stocks, wanted
    ):
        rows = _variants(stocks)
        product = SimpleNamespace(id=1)
        active = [row for row in rows if row.is_active]

        try:
            demanded, resolved = resolve_demand(
                {(1, None): wanted}, {1: product}, {1: rows}, {}
            )
        except StockUnavailable as refusal:
            self.assertNotEqual(len(active), 1)
            self.assertTrue(all(row.stock < wanted for row in active))
            self.assertLess(refusal.available, wanted)
            return

        chosen = resolved[(1, None)]
        self.assertTrue(chosen.is_active)
        self.assertEqual(demanded, {(1, chosen.pk): wanted})
        if len(active) > 1:
            self.assertGreaterEqual(chosen.stock, wanted)


class AvailabilityProperties(SimpleTestCase):
    @PROPERTY
    @given(stock=counts, safety=counts, held=counts, wanted=quantities)
    def test_a_variantless_product_sells_stock_less_safety_and_holds(
        self, stock, safety, held, wanted
    ):
        product = SimpleNamespace(id=1, stock=stock, safety_stock=safety)

        refused = _refused({(1, None): wanted}, product, [], {(1, None): held})

        self.assertEqual(refused, wanted > stock - safety - held)

    @PROPERTY
    @given(stock=counts, safety=counts, held=counts, loose=counts, wanted=quantities)
    def test_a_sole_variant_carries_the_variantless_holds_once(
        self, stock, safety, held, loose, wanted
    ):
        rows = _variants([(True, stock)])
        product = SimpleNamespace(id=1, safety_stock=safety)

        refused = _refused(
            {(1, 1): wanted}, product, rows, {(1, 1): held, (1, None): loose}
        )

        self.assertEqual(refused, wanted > stock - held - loose - safety)

    @PROPERTY
    @given(
        stocks=st.lists(counts, min_size=2, max_size=4),
        safety=counts,
        wanted=st.lists(quantities, min_size=2, max_size=4),
    )
    def test_both_the_variant_and_the_product_limit_apply(self, stocks, safety, wanted):
        rows = _variants([(True, stock) for stock in stocks])
        product = SimpleNamespace(id=1, safety_stock=safety)
        demanded = {
            (1, row.pk): units for row, units in zip(rows, wanted, strict=False)
        }

        refused = _refused(demanded, product, rows, {})

        over_variant = any(
            demanded[(1, row.pk)] > row.stock for row in rows[: len(demanded)]
        )
        over_product = sum(demanded.values()) > sum(stocks) - safety
        self.assertEqual(refused, over_variant or over_product)
