"""Checkout/refund integration of the policy-driven tax seam.

The pure arithmetic is pinned in ``tax/tests.py``; here the pins are the order
rows: the frozen snapshot, its reconciliation with ``total_amount``, the
refusal (never a zero) when a rate cannot be resolved, and refunds reading the
snapshot instead of re-quoting.
"""

from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import override_settings
from django.utils import timezone

from common.testing import ApiTestCase
from orders import tax as orders_tax_module
from orders.models import (
    Coupon,
    Order,
    OrderItem,
    OrderTaxLine,
    Refund,
    ReturnRequest,
    ReturnRequestLine,
)
from orders.returns import refund_amount_for_return
from orders.tax import assert_order_tax_reconciles
from shipping.models import ShippingMethod, ShippingRate
from tax import policy as tax_policy_module
from tax import regimes as tax_regimes_module
from tax.models import TaxPolicy, TaxRate
from tax.regimes import TaxRegime, register_regime, registered_regimes

TAX_ON = override_settings(
    TAX_POLICY_ENABLED=True,
    TAX_REGIME="IN-GST",
    TAX_DEFAULT_COUNTRY="IN",
    TAX_SELLER_JURISDICTION="IN-KA",
)

EFFECTIVE = date(2026, 1, 1)


def _rule(
    tax_kind="cgst",
    rate="9",
    tax_code="standard",
    applies=("merchandise", "shipping"),
    **overrides,
):
    values = {
        "tax_kind": tax_kind,
        "rate": Decimal(rate),
        "jurisdiction": "IN",
        "applies_to": list(applies),
        "tax_code": tax_code,
    }
    values.update(overrides)
    return values


class TaxTestCase(ApiTestCase):
    def make_policy(
        self,
        *,
        rules=None,
        regime="IN-GST",
        code="in-gst",
        version="2026-04-01",
        place="",
        currency="INR",
        inclusive=True,
        effective_from=EFFECTIVE,
        effective_to=None,
        **overrides,
    ):
        policy = TaxPolicy.objects.create(
            regime=regime,
            code=code,
            version=version,
            place_of_supply=place,
            currency=currency,
            inclusive=inclusive,
            effective_from=effective_from,
            effective_to=effective_to,
            **overrides,
        )
        for rule in (
            rules
            if rules is not None
            else [_rule(tax_kind="cgst"), _rule(tax_kind="sgst")]
        ):
            TaxRate.objects.create(policy=policy, **rule)
        return policy

    def setUp(self):
        self.buyer = self.make_user("buyer")
        _, self.token = self.api_login("buyer")
        self.product = self.make_product(
            name="Rose Aurum", price="500.00", stock=10, category="Floral"
        )
        self.product.tax_code = "standard"
        self.product.hsn_code = "33049910"
        self.product.save(update_fields=["tax_code", "hsn_code"])
        self.cart_data = self.seed_session_cart([(self.product, 2)])

    def order(self):
        res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)
        return Order.objects.get(pk=res.data["id"])


@TAX_ON
class InclusiveGstCheckoutTests(TaxTestCase):
    def test_inclusive_gst_freezes_the_split_and_keeps_the_total(self):
        self.make_policy(
            rules=[
                _rule(tax_kind="cgst", rate="9"),
                _rule(tax_kind="sgst", rate="9"),
            ]
        )
        order = self.order()
        # 1000.00 inclusive at 18%: 152.54 tax inside the price, split 76.27.
        self.assertEqual(order.total_amount, Decimal("1000.00"))
        self.assertEqual(order.tax_amount, Decimal("152.54"))
        self.assertTrue(order.tax_inclusive)
        snapshot = list(order.tax_lines.order_by("tax_kind"))
        self.assertEqual([line.tax_kind for line in snapshot], ["cgst", "sgst"])
        self.assertEqual([line.tax_amount for line in snapshot], [Decimal("76.27")] * 2)
        self.assertEqual([line.rate for line in snapshot], [Decimal("9.000")] * 2)
        self.assertEqual({line.hsn_code for line in snapshot}, {"33049910"})
        self.assertEqual({line.policy_version for line in snapshot}, {"2026-04-01"})
        item = order.items.get()
        self.assertEqual(item.tax_amount, Decimal("152.54"))
        self.assertIsNotNone(item.variant_id)
        self.assertEqual(item.product_name, self.product.name)
        assert_order_tax_reconciles(order)

    def test_the_snapshot_sums_to_the_order_tax_and_total(self):
        self.make_policy()
        order = self.order()
        snapshot_sum = sum(
            (line.tax_amount for line in order.tax_lines.all()), Decimal("0.00")
        )
        self.assertEqual(snapshot_sum, order.tax_amount)
        self.assertEqual(
            sum((item.subtotal for item in order.items.all()), Decimal("0.00"))
            - order.discount_amount
            + order.shipping_amount,
            order.total_amount,
        )

    def test_discount_is_allocated_pro_rata_before_tax(self):
        coupon = Coupon.objects.create(
            code="TENOFF",
            discount_type="fixed",
            discount_value=Decimal("100.00"),
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
        )
        self.make_policy()
        res = self.checkout(coupon_code=coupon.code)
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(pk=res.data["id"])
        self.assertEqual(order.discount_amount, Decimal("100.00"))
        bases = {line.taxable_base for line in order.tax_lines.all()}
        # Both inclusive components share the NET taxable value:
        # 900.00 discounted gross - 137.29 extracted tax = 762.71.
        self.assertEqual(bases, {Decimal("762.71")})
        # 900.00 inclusive at 18% = 137.29 (68.64 + 68.64 rounded per kind).
        self.assertEqual(order.tax_amount, Decimal("137.28"))

    def test_shipping_taxability_always_taxes_the_delivery_charge(self):
        method = ShippingMethod.objects.create(code="flat", name="Flat")
        ShippingRate.objects.create(
            method=method, amount=Decimal("118.00"), region="", postal_code_prefix=""
        )
        self.make_policy(shipping_taxability="always")
        res = self.checkout(shipping_method="flat")
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(pk=res.data["id"])
        shipping_lines = [
            line for line in order.tax_lines.all() if line.order_item_id is None
        ]
        self.assertEqual(len(shipping_lines), 2)
        self.assertEqual(
            sum((line.tax_amount for line in shipping_lines), Decimal("0.00")),
            Decimal("18.00"),
        )
        assert_order_tax_reconciles(order)

    def test_shipping_never_taxable_adds_no_shipping_line(self):
        method = ShippingMethod.objects.create(code="flat", name="Flat")
        ShippingRate.objects.create(
            method=method, amount=Decimal("118.00"), region="", postal_code_prefix=""
        )
        self.make_policy(shipping_taxability="never")
        res = self.checkout(shipping_method="flat")
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(pk=res.data["id"])
        self.assertFalse(order.tax_lines.filter(order_item__isnull=True).exists())
        assert_order_tax_reconciles(order)


@override_settings(COD_ENABLED=True)
@TAX_ON
class ExclusiveCheckoutTests(TaxTestCase):
    def test_exclusive_tax_is_added_to_the_total_and_the_gateway_amount(self):
        self.make_policy(
            rules=[_rule(tax_kind="vat", rate="18")],
            inclusive=False,
        )
        order = self.order()
        self.assertEqual(order.tax_amount, Decimal("180.00"))
        self.assertFalse(order.tax_inclusive)
        self.assertEqual(order.total_amount, Decimal("1180.00"))
        assert_order_tax_reconciles(order)

    def test_cod_cap_is_judged_on_the_post_tax_total(self):
        with override_settings(COD_MAX_ORDER_TOTAL=Decimal("1100.00")):
            self.make_policy(
                rules=[_rule(tax_kind="vat", rate="18")],
                inclusive=False,
            )
            res = self.checkout(payment_method="cod")
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_inclusive_total_stays_under_the_same_cod_cap(self):
        with override_settings(COD_MAX_ORDER_TOTAL=Decimal("1100.00")):
            self.make_policy()
            res = self.checkout(payment_method="cod")
        self.assertEqual(res.status_code, 201, res.data)


@TAX_ON
class TaxRefusalTests(TaxTestCase):
    def test_no_effective_policy_refuses_checkout(self):
        res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("Tax could not be priced", str(res.data))
        self.assertEqual(Order.objects.count(), 0)

    def test_a_policy_in_another_currency_refuses(self):
        self.make_policy(currency="EUR")
        res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_an_unpriced_tax_code_refuses_checkout(self):
        self.product.tax_code = "luxury"
        self.product.save(update_fields=["tax_code"])
        self.make_policy()
        res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("Tax could not be priced", str(res.data))
        self.assertEqual(Order.objects.count(), 0)

    def test_an_expired_policy_refuses_checkout(self):
        self.make_policy(effective_to=date(2026, 6, 1))
        res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Order.objects.count(), 0)


class DisabledTaxTests(TaxTestCase):
    def test_default_is_off_and_an_unconfigured_store_sells_as_before(self):
        order = self.order()
        self.assertEqual(order.tax_amount, Decimal("0.00"))
        self.assertTrue(order.tax_inclusive)
        self.assertFalse(order.tax_lines.exists())
        self.assertEqual(order.total_amount, Decimal("1000.00"))


@TAX_ON
class SnapshotImmutabilityTests(TaxTestCase):
    def test_a_snapshot_row_refuses_a_re_save(self):
        self.make_policy()
        line = self.order().tax_lines.first()
        line.tax_amount = Decimal("0.00")
        with self.assertRaises(TypeError):
            line.save()

    def test_each_bulk_rewrite_is_refused_by_name(self):
        from orders.models import OrderTaxLine

        rows = OrderTaxLine.objects.all()
        for rewrite in (
            lambda: rows.update(tax_amount=Decimal("0.00")),
            lambda: rows.bulk_update([], ["tax_amount"]),
            lambda: rows.bulk_create([], update_conflicts=True),
            rows.delete,
        ):
            with self.assertRaises(TypeError) as caught:
                rewrite()
            self.assertEqual(str(caught.exception), "OrderTaxLine rows are append-only")

    def test_editing_the_live_rate_never_moves_a_historical_order(self):
        policy = self.make_policy()
        order = self.order()
        before = list(order.tax_lines.values_list("tax_amount", flat=True))
        rate = policy.rates.first()
        rate.rate = Decimal("28.000")
        rate.save()
        order.refresh_from_db()
        self.assertEqual(order.tax_amount, Decimal("152.54"))
        self.assertEqual(
            list(order.tax_lines.values_list("tax_amount", flat=True)), before
        )

    def test_a_snapshot_row_cannot_be_written_by_bulk_update(self):
        self.make_policy()
        line = self.order().tax_lines.first()
        with self.assertRaises(TypeError):
            OrderTaxLine.objects.filter(pk=line.pk).update(tax_amount=Decimal("0.00"))
        line.refresh_from_db()
        self.assertEqual(line.tax_amount, Decimal("76.27"))

    def test_bulk_update_and_delete_are_refused_too(self):
        self.make_policy()
        line = self.order().tax_lines.first()
        line.tax_amount = Decimal("0.00")
        with self.assertRaises(TypeError):
            OrderTaxLine.objects.bulk_update([line], ["tax_amount"])
        with self.assertRaises(TypeError):
            OrderTaxLine.objects.filter(pk=line.pk).delete()
        line.refresh_from_db()
        self.assertEqual(line.tax_amount, Decimal("76.27"))


@TAX_ON
class ReturnTaxTests(TaxTestCase):
    def _return(self, order, item, quantity):
        request = ReturnRequest.objects.create(order=order, reason_code="changed_mind")
        ReturnRequestLine.objects.create(
            return_request=request, order_item=item, quantity_returned=quantity
        )
        return request

    def test_a_partial_return_of_an_exclusive_line_adds_its_tax_share(self):
        self.make_policy(
            rules=[_rule(tax_kind="vat", rate="18")],
            inclusive=False,
        )
        order = self.order()
        item = order.items.get()
        request = self._return(order, item, 1)
        # 500 line value + half of the 180.00 tax.
        self.assertEqual(refund_amount_for_return(request), Decimal("590.00"))

    def test_an_inclusive_return_needs_no_tax_addition(self):
        self.make_policy()
        order = self.order()
        item = order.items.get()
        request = self._return(order, item, 1)
        self.assertEqual(refund_amount_for_return(request), Decimal("500.00"))

    def test_a_rate_edit_cannot_move_a_return_refund(self):
        policy = self.make_policy(
            rules=[_rule(tax_kind="vat", rate="18")],
            inclusive=False,
        )
        order = self.order()
        item = order.items.get()
        request = self._return(order, item, 1)
        rate = policy.rates.first()
        rate.rate = Decimal("28.000")
        rate.save()
        self.assertEqual(refund_amount_for_return(request), Decimal("590.00"))

    def test_a_full_return_sweeps_the_remaining_balance(self):
        self.make_policy(
            rules=[_rule(tax_kind="vat", rate="18")],
            inclusive=False,
        )
        order = self.order()
        item = order.items.get()
        request = self._return(order, item, 2)
        # A completing return keeps the remaining-balance rule: total is 1180.
        self.assertIsNone(refund_amount_for_return(request))

    def test_refund_allocation_never_re_quotes_tax(self):
        self.make_policy(
            rules=[_rule(tax_kind="vat", rate="18")],
            inclusive=False,
        )
        order = self.order()
        item = order.items.get()
        request = self._return(order, item, 1)
        with (
            mock.patch.object(
                tax_policy_module, "quote_tax", side_effect=AssertionError("re-quoted")
            ),
            mock.patch.object(
                orders_tax_module,
                "quote_order_tax",
                side_effect=AssertionError("re-quoted"),
            ),
        ):
            self.assertEqual(refund_amount_for_return(request), Decimal("590.00"))

    def test_refund_ceiling_is_still_the_captured_total(self):
        self.make_policy(
            rules=[_rule(tax_kind="vat", rate="18")],
            inclusive=False,
        )
        order = self.order()
        item = order.items.get()
        request = self._return(order, item, 1)
        Refund.objects.create(
            order=order,
            amount=Decimal("1000.00"),
            reason="test refund",
            status=Refund.Status.PROCESSED,
            kind=Refund.Kind.PARTIAL,
        )
        # settled balance 180.00 caps the 590.00 line refund.
        self.assertEqual(refund_amount_for_return(request), Decimal("180.00"))


class RegimeRegistryTests(ApiTestCase):
    def test_gst_and_vat_are_registered(self):
        self.assertIn("IN-GST", registered_regimes())
        self.assertIn("EU-VAT", registered_regimes())

    def test_a_downstream_regime_registers_without_touching_the_engine(self):
        class GulfVAT(TaxRegime):
            code = "GCC-VAT"
            label = "Gulf VAT"
            default_currency = "AED"

        register_regime(GulfVAT())
        try:
            self.assertIn("GCC-VAT", registered_regimes())
            TaxPolicy.objects.create(
                regime="GCC-VAT",
                code="ae-vat",
                version="1",
                currency="AED",
                effective_from=EFFECTIVE,
            ).full_clean()
        finally:
            tax_regimes_module._REGISTRY.pop("GCC-VAT", None)

    def test_an_unregistered_regime_is_refused_by_the_table(self):
        policy = TaxPolicy(
            regime="NOT-A-REGIME",
            code="x",
            version="1",
            currency="INR",
            effective_from=EFFECTIVE,
        )
        with self.assertRaises(ValidationError):
            policy.full_clean()

    def test_a_rate_must_name_a_known_target(self):
        policy = TaxPolicy.objects.create(
            regime="IN-GST",
            code="x",
            version="1",
            currency="INR",
            effective_from=EFFECTIVE,
        )
        rate = TaxRate(
            policy=policy, tax_kind="vat", rate=Decimal("5"), applies_to=["bogus"]
        )
        with self.assertRaises(ValidationError):
            rate.full_clean()

    def test_an_exempt_rate_must_say_why(self):
        policy = TaxPolicy.objects.create(
            regime="IN-GST",
            code="x",
            version="1",
            currency="INR",
            effective_from=EFFECTIVE,
        )
        rate = TaxRate(
            policy=policy,
            tax_kind="vat",
            rate=Decimal("0"),
            applies_to=["merchandise"],
            exempt=True,
        )
        with self.assertRaises(ValidationError):
            rate.full_clean()


class TaxHelperTests(TaxTestCase):
    """Direct pins for the order-facing helpers (outside the checkout view)."""

    def test_destination_from_reads_the_validated_body(self):
        from orders.tax import destination_from

        with override_settings(TAX_DEFAULT_COUNTRY="IN"):
            destination = destination_from({"state": "Karnataka", "pincode": "560001"})
            empty = destination_from({"state": None, "pincode": None})
            numbers = destination_from({"state": 12, "pincode": 34})
        self.assertEqual(destination.country, "IN")
        self.assertEqual(destination.region, "Karnataka")
        self.assertEqual(destination.postal_code, "560001")
        self.assertEqual(empty.region, "")
        self.assertEqual(empty.postal_code, "")
        self.assertEqual(numbers.region, "12")
        self.assertEqual(numbers.postal_code, "34")

    def test_taxable_lines_resolve_variant_then_product(self):
        from types import SimpleNamespace

        from orders.tax import taxable_lines
        from tax.regimes import GSTRegime

        product = SimpleNamespace(tax_code="product-code", hsn_code="1111")
        variant = SimpleNamespace(tax_code="variant-code", hsn_code="2222")
        blank = SimpleNamespace(tax_code="", hsn_code="")
        cart_item = SimpleNamespace(id=7, product=product, variant=variant, quantity=2)
        lines = taxable_lines(
            cart_items=[cart_item],
            unit_prices={7: Decimal("10.00")},
            line_variants={7: variant},
            regime=GSTRegime(),
        )
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].key, "7")
        self.assertEqual(lines[0].tax_code, "variant-code")
        self.assertEqual(lines[0].hsn_code, "2222")
        self.assertEqual(lines[0].unit_price, Decimal("10.00"))
        self.assertEqual(lines[0].quantity, 2)
        # With no resolved variant, the cart's own variant is the fallback.
        lines = taxable_lines(
            cart_items=[cart_item],
            unit_prices={7: Decimal("10.00")},
            line_variants=None,
            regime=GSTRegime(),
        )
        self.assertEqual(lines[0].tax_code, "variant-code")
        # A blank variant falls through to the product, then to "standard".
        cart_item.variant = blank
        lines = taxable_lines(
            cart_items=[cart_item],
            unit_prices={7: Decimal("10.00")},
            line_variants=None,
            regime=GSTRegime(),
        )
        self.assertEqual(lines[0].tax_code, "product-code")
        self.assertEqual(lines[0].hsn_code, "1111")
        cart_item.product = blank
        lines = taxable_lines(
            cart_items=[cart_item],
            unit_prices={7: Decimal("10.00")},
            line_variants=None,
            regime=GSTRegime(),
        )
        self.assertEqual(lines[0].tax_code, "standard")
        self.assertEqual(lines[0].hsn_code, "")
        # No attribute at all: still the regime's standard default, never
        # "XXXX" and never an AttributeError.
        cart_item.product = SimpleNamespace()
        cart_item.variant = None
        lines = taxable_lines(
            cart_items=[cart_item],
            unit_prices={7: Decimal("10.00")},
            line_variants=None,
            regime=GSTRegime(),
        )
        self.assertEqual(lines[0].tax_code, "standard")
        self.assertEqual(lines[0].hsn_code, "")
        # A resolved variant in the scan wins over the cart's blank one.
        cart_item.variant = SimpleNamespace()
        lines = taxable_lines(
            cart_items=[cart_item],
            unit_prices={7: Decimal("10.00")},
            line_variants={7: variant},
            regime=GSTRegime(),
        )
        self.assertEqual(lines[0].tax_code, "variant-code")
        self.assertEqual(lines[0].hsn_code, "2222")

    def test_quote_order_tax_allocates_in_the_policy_currency(self):
        from orders.tax import quote_order_tax
        from tax.policy import TaxableLine, TaxRule
        from tax.regimes import GSTRegime

        policy = GSTRegime().build_policy(
            code="jpy",
            version="1",
            place_of_supply="JP",
            currency="JPY",
            inclusive=False,
            rules=[TaxRule("t", Decimal("0"), "JP", False)],
        )
        lines = [
            TaxableLine("a", "standard", Decimal("100.00"), 1),
            TaxableLine("b", "standard", Decimal("100.00"), 1),
        ]
        quote = quote_order_tax(
            policy=policy,
            lines=lines,
            discount_amount=Decimal("1"),
            shipping_amount=Decimal("0"),
        )
        # One whole yen goes to the first line: the 2-dp split would be 0.50 each.
        bases = {line.line_key: line.base for line in quote.lines}
        self.assertEqual(bases, {"a": Decimal("99"), "b": Decimal("100")})

    def test_record_tax_snapshot_writes_every_frozen_field(self):
        from orders.tax import record_tax_snapshot
        from tax.policy import TaxLineQuote, TaxQuote

        order = self.order()
        item = order.items.get()
        quote = TaxQuote(
            currency="EUR",
            policy_code="in-gst",
            policy_version="2026-04-01",
            place_of_supply="IN-KA",
            inclusive=True,
            lines=(
                TaxLineQuote(
                    line_key="1",
                    tax_kind="cgst",
                    jurisdiction="IN",
                    rate=Decimal("9.000"),
                    base=Decimal("500.00"),
                    amount=Decimal("41.28"),
                    inclusive=True,
                    reverse_charge=True,
                    exemption_reason="why",
                    tax_code="standard",
                    hsn_code="3304",
                ),
            ),
            merchandise_tax=Decimal("41.28"),
            shipping_tax=Decimal("0.00"),
            tax_total=Decimal("41.28"),
            payable_total=Decimal("500.00"),
        )
        record_tax_snapshot(
            order=order,
            quote=quote,
            items_by_key={"1": item},
            customer_tax_id="GSTIN-X",
        )
        row = order.tax_lines.get()
        self.assertEqual(row.order_item_id, item.pk)
        self.assertEqual(row.tax_kind, "cgst")
        self.assertEqual(row.jurisdiction, "IN")
        self.assertEqual(row.rate, Decimal("9.000"))
        self.assertEqual(row.taxable_base, Decimal("500.00"))
        self.assertEqual(row.tax_amount, Decimal("41.28"))
        self.assertEqual(row.currency, "EUR")
        self.assertTrue(row.inclusive)
        self.assertTrue(row.reverse_charge)
        self.assertEqual(row.exemption_reason, "why")
        self.assertEqual(row.tax_code, "standard")
        self.assertEqual(row.hsn_code, "3304")
        self.assertEqual(row.place_of_supply, "IN-KA")
        self.assertEqual(row.customer_tax_id, "GSTIN-X")
        self.assertEqual(row.policy_code, "in-gst")
        self.assertEqual(row.policy_version, "2026-04-01")
        item.refresh_from_db()
        self.assertEqual(item.tax_amount, Decimal("41.28"))

    def test_record_tax_snapshot_defaults_the_customer_tax_id_to_empty(self):
        from orders.tax import record_tax_snapshot
        from tax.policy import TaxLineQuote, TaxQuote

        order = self.order()
        item = order.items.get()
        quote = TaxQuote(
            currency="INR",
            policy_code="p",
            policy_version="1",
            place_of_supply="",
            inclusive=True,
            lines=(
                TaxLineQuote(
                    line_key="1",
                    tax_kind="t",
                    jurisdiction="",
                    rate=Decimal("1"),
                    base=Decimal("1.00"),
                    amount=Decimal("0.01"),
                    inclusive=True,
                ),
            ),
            merchandise_tax=Decimal("0.01"),
            shipping_tax=Decimal("0.00"),
            tax_total=Decimal("0.01"),
            payable_total=Decimal("1.00"),
        )
        record_tax_snapshot(order=order, quote=quote, items_by_key={"1": item})
        self.assertEqual(order.tax_lines.get().customer_tax_id, "")

    def test_assert_reconciles_accepts_an_order_with_no_tax(self):
        order = Order.objects.create(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("0.00"),
        )
        assert_order_tax_reconciles(order)

    def test_assert_reconciles_refuses_a_tax_amount_that_disagrees(self):
        from tax.policy import TaxNotReconciled

        order = self.order()
        order.tax_amount = order.tax_amount + Decimal("0.01")
        with self.assertRaisesRegex(TaxNotReconciled, "tax snapshot"):
            assert_order_tax_reconciles(order)

    def test_assert_reconciles_refuses_a_total_that_disagrees(self):
        from tax.policy import TaxNotReconciled

        order = self.order()
        order.total_amount = order.total_amount + Decimal("0.01")
        with self.assertRaisesRegex(TaxNotReconciled, "lines reconcile"):
            assert_order_tax_reconciles(order)

    def test_regime_for_names_an_unknown_regime(self):
        from orders.tax import TaxUnavailable, regime_for

        with override_settings(TAX_REGIME="NOT-A-REGIME"):
            with self.assertRaisesRegex(TaxUnavailable, "NOT-A-REGIME"):
                regime_for()

    def test_resolve_policy_snapshots_the_resolved_place(self):
        from orders.tax import resolve_policy
        from tax.policy import TaxableLine

        policy = self.make_policy(place="IN-KA")
        lines = [TaxableLine("1", "standard", Decimal("10.00"), 1)]
        with override_settings(TAX_DEFAULT_COUNTRY="IN"):
            resolved = resolve_policy(
                body={"state": "KA", "pincode": "560001"},
                lines=lines,
                currency="INR",
                as_of=date(2026, 6, 1),
            )
        self.assertEqual(resolved.place_of_supply, "IN-KA")
        self.assertEqual(resolved.code, policy.code)

    def test_resolve_policy_honours_as_of(self):
        from orders.tax import resolve_policy
        from tax.policy import TaxableLine

        self.make_policy(
            place="IN-KA",
            effective_from=date(2026, 1, 1),
            effective_to=date(2026, 6, 1),
        )
        lines = [TaxableLine("1", "standard", Decimal("10.00"), 1)]
        with override_settings(TAX_DEFAULT_COUNTRY="IN"):
            resolve_policy(
                body={"state": "KA"},
                lines=lines,
                currency="INR",
                as_of=date(2026, 6, 1),
            )
            with self.assertRaises(tax_policy_module.TaxRateUnavailable):
                resolve_policy(
                    body={"state": "KA"},
                    lines=lines,
                    currency="INR",
                    as_of=date(2026, 12, 17),
                )

    def test_resolve_policy_defaults_do_not_leak_into_the_place(self):
        from orders.tax import resolve_policy
        from tax.policy import TaxableLine

        self.make_policy(place="")
        service = TaxableLine("1", "standard", Decimal("10.00"), 1, kind="service")
        resolved = resolve_policy(
            body={"state": "KA"},
            lines=[service],
            currency="INR",
            as_of=date(2026, 6, 1),
        )
        self.assertEqual(resolved.place_of_supply, "KA")
        resolved = resolve_policy(
            body={"state": "KA"},
            lines=[TaxableLine("1", "standard", Decimal("10.00"), 1)],
            currency="INR",
            as_of=date(2026, 6, 1),
            customer_tax_id="DE1",
            customer_jurisdiction="DE-BE",
        )
        self.assertEqual(resolved.place_of_supply, "KA")

    def test_resolve_policy_passes_a_b2b_registration_through(self):
        from orders.tax import resolve_policy
        from tax.policy import TaxableLine

        self.make_policy(place="")
        service = TaxableLine("1", "standard", Decimal("10.00"), 1, kind="service")
        resolved = resolve_policy(
            body={"state": "KA"},
            lines=[service],
            currency="INR",
            as_of=date(2026, 6, 1),
            customer_tax_id="DE123",
            customer_jurisdiction="DE-BE",
        )
        self.assertEqual(resolved.place_of_supply, "DE-BE")

    def test_destination_from_normalises_with_the_regime(self):
        from orders.tax import destination_from
        from tax.regimes import GSTRegime

        with override_settings(TAX_DEFAULT_COUNTRY="IN"):
            destination = destination_from({"state": "Karnataka"}, GSTRegime())
        self.assertEqual(destination.region, "KA")
        self.assertEqual(destination.country, "IN")

    def test_refund_request_amount_includes_exclusive_tax(self):
        from orders.views.refund import refund_request_amount

        self.make_policy(
            rules=[_rule(tax_kind="vat", rate="18")],
            inclusive=False,
        )
        with TAX_ON:
            order = self.order()
        item = order.items.get()
        self.assertEqual(refund_request_amount(order, [item.id]), Decimal("1180.00"))

    def test_refund_request_amount_is_unchanged_for_inclusive_tax(self):
        from orders.views.refund import refund_request_amount

        self.make_policy()
        with TAX_ON:
            order = self.order()
        item = order.items.get()
        self.assertEqual(refund_request_amount(order, [item.id]), Decimal("1000.00"))

    def test_refund_tax_share_sums_every_returned_line(self):
        self.make_policy(
            rules=[_rule(tax_kind="vat", rate="18")],
            inclusive=False,
        )
        with TAX_ON:
            order = self.order()
        item = order.items.get()
        second = OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            price=item.price,
            quantity=1,
            subtotal=item.price,
        )
        source = order.tax_lines.get()
        OrderTaxLine.objects.create(
            order=order,
            order_item=second,
            tax_kind=source.tax_kind,
            jurisdiction=source.jurisdiction,
            rate=source.rate,
            taxable_base=source.taxable_base,
            tax_amount=Decimal("180.00"),
            currency=source.currency,
            inclusive=False,
            policy_code=source.policy_code,
            policy_version=source.policy_version,
        )
        request = ReturnRequest.objects.create(order=order, reason_code="changed_mind")
        ReturnRequestLine.objects.create(
            return_request=request, order_item=item, quantity_returned=1
        )
        ReturnRequestLine.objects.create(
            return_request=request, order_item=second, quantity_returned=1
        )
        from orders.tax import refund_tax_share

        lines = list(request.lines.all())
        # 90.00 for the half of the first item + 180.00 for the whole second.
        self.assertEqual(refund_tax_share(order=order, lines=lines), Decimal("270.00"))


@override_settings(COD_ENABLED=True)
@TAX_ON
class CheckoutTaxIntegrationTests(TaxTestCase):
    """The checkout call sites around the quote: regime hand-off and row fields."""

    def test_the_policy_regime_rebuilds_line_codes(self):
        self.make_policy(regime="IN-GST", place="")
        with override_settings(TAX_REGIME="EU-VAT"):
            order = self.order()
        # The row is GST even though the store default is VAT: the rebuild
        # uses the governed policy's regime, and GST resolves the HSN.
        self.assertEqual(order.tax_lines.first().hsn_code, "33049910")

    def test_an_empty_policy_regime_keeps_the_configured_regime(self):
        self.make_policy(regime="", place="")
        order = self.order()
        self.assertEqual(order.tax_lines.first().hsn_code, "33049910")

    def test_coupon_payment_method_and_key_survive_tax(self):
        coupon = Coupon.objects.create(
            code="TENOFF",
            discount_type="fixed",
            discount_value=Decimal("100.00"),
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
        )
        self.make_policy()
        res = self.checkout(
            coupon_code=coupon.code,
            payment_method="cod",
            idempotency_key="fixed-key",
        )
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(pk=res.data["id"])
        self.assertEqual(order.coupon_id, coupon.id)
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertEqual(order.idempotency_key, "fixed-key")

    def test_a_shipping_method_survives_tax(self):
        method = ShippingMethod.objects.create(code="flat", name="Flat")
        ShippingRate.objects.create(
            method=method, amount=Decimal("49.00"), region="", postal_code_prefix=""
        )
        self.make_policy(shipping_taxability="never")
        res = self.checkout(shipping_method="flat")
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(pk=res.data["id"])
        self.assertEqual(order.shipping_method_id, method.id)
        self.assertEqual(order.shipping_method_code, "flat")

    def test_a_guest_checkout_freezes_tax_and_keeps_its_token(self):
        from django.test import Client

        guest = Client()
        self.seed_session_cart([(self.product, 1)], client=guest)
        self.make_policy()
        res = guest.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email="guest@example.com"),
            format="json",
            HTTP_IDEMPOTENCY_KEY="guest-key",
        )
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(pk=res.data["id"])
        self.assertTrue(order.guest_token)
        self.assertTrue(order.tax_lines.exists())


class MutationPinOrderTests(TaxTestCase):
    """Literal pins for the order-side branches the gate's survivor list named."""

    def test_bulk_create_conflict_update_cannot_rewrite_a_snapshot(self):
        self.make_policy()
        with TAX_ON:
            order = self.order()
        line = order.tax_lines.first()
        line.tax_amount = Decimal("0.00")
        with self.assertRaises(TypeError):
            OrderTaxLine.objects.bulk_create(
                [line],
                update_conflicts=True,
                unique_fields=["id"],
                update_fields=["tax_amount"],
            )
        line.refresh_from_db()
        self.assertEqual(line.tax_amount, Decimal("76.27"))

    def test_plain_bulk_create_is_still_allowed(self):
        self.make_policy()
        with TAX_ON:
            order = self.order()
        source = order.tax_lines.first()
        clone = OrderTaxLine(
            order=order,
            order_item=source.order_item,
            tax_kind="cess",
            jurisdiction=source.jurisdiction,
            rate=source.rate,
            taxable_base=source.taxable_base,
            tax_amount=Decimal("1.00"),
            currency=source.currency,
            policy_code=source.policy_code,
            policy_version=source.policy_version,
        )
        OrderTaxLine.objects.bulk_create([clone])
        self.assertTrue(
            order.tax_lines.filter(tax_kind="cess", tax_amount=Decimal("1.00")).exists()
        )

    def test_reconcile_checks_every_items_tax_copy(self):
        from tax.policy import TaxNotReconciled

        self.make_policy()
        with TAX_ON:
            order = self.order()
        item = order.items.get()
        OrderItem.objects.filter(pk=item.pk).update(tax_amount=Decimal("0.00"))
        with self.assertRaisesRegex(TaxNotReconciled, "item"):
            assert_order_tax_reconciles(order)

    def test_the_quote_freezes_the_resolved_variants_tax_code_and_hsn(self):
        variant = self.product.variants.first()
        variant.tax_code = "variant-code"
        variant.hsn_code = "2222"
        variant.save(update_fields=["tax_code", "hsn_code"])
        self.product.tax_code = "product-code"
        self.product.hsn_code = "1111"
        self.product.save(update_fields=["tax_code", "hsn_code"])
        self.make_policy(
            rules=[
                _rule(tax_kind=kind, tax_code="variant-code")
                for kind in ("cgst", "sgst")
            ]
        )
        with TAX_ON:
            order = self.order()
        line = order.tax_lines.first()
        self.assertEqual(line.tax_code, "variant-code")
        self.assertEqual(line.hsn_code, "2222")

    def test_state_name_resolves_to_its_gst_code(self):
        self.make_policy(place="IN-KA")
        with TAX_ON:
            res = self.checkout(state="Karnataka")
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(pk=res.data["id"])
        self.assertEqual(order.tax_lines.first().place_of_supply, "IN-KA")

    def test_the_regime_rebuild_also_uses_the_resolved_variants_codes(self):
        variant = self.product.variants.first()
        variant.tax_code = "variant-code"
        variant.hsn_code = "2222"
        variant.save(update_fields=["tax_code", "hsn_code"])
        self.make_policy(
            regime="IN-GST",
            place="",
            rules=[
                _rule(tax_kind=kind, tax_code="variant-code")
                for kind in ("cgst", "sgst")
            ],
        )
        with override_settings(TAX_REGIME="EU-VAT"):
            with TAX_ON:
                order = self.order()
        line = order.tax_lines.first()
        self.assertEqual(line.tax_code, "variant-code")
        self.assertEqual(line.hsn_code, "2222")

    def test_a_prepaid_order_is_pending_and_a_named_variant_is_frozen(self):
        variant = self.product.variants.first()
        variant.sku = "SKU-NAMED"
        variant.name = "Named"
        variant.save(update_fields=["sku", "name"])
        self.client.post(
            "/api/v1/store/cart/",
            {"product_id": self.product.id, "variant_id": variant.id, "quantity": 1},
            format="json",
        )
        self.make_policy()
        with TAX_ON:
            order = self.order()
        self.assertEqual(order.payment_status, "pending")
        named = order.items.get(variant=variant)
        self.assertEqual(named.sku, "SKU-NAMED")
        self.assertEqual(named.variant_name, "Named")

    def test_a_product_only_cart_line_freezes_an_empty_sku(self):
        self.make_policy()
        with TAX_ON:
            order = self.order()
        item = order.items.get()
        self.assertEqual(item.sku, "")
        self.assertEqual(item.variant_name, self.product.name)

    def test_the_tax_retry_keeps_the_policy_and_its_lines(self):
        from orders.checkout import placement as checkout_placement

        self.make_policy()
        real = checkout_placement.create_order_row
        calls = []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                from django.db import IntegrityError

                raise IntegrityError("simulated order-number race")
            return real(*args, **kwargs)

        with TAX_ON:
            with mock.patch.object(
                checkout_placement, "create_order_row", side_effect=flaky
            ):
                res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(calls), 2)
        order = Order.objects.get(pk=res.data["id"])
        self.assertEqual(order.tax_amount, Decimal("152.54"))
        self.assertEqual(order.tax_lines.count(), 2)

    def test_refusal_keeps_the_error_key(self):
        with TAX_ON:
            res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("error", res.data)


class TaxRateTargetScopeTests(TaxTestCase):
    def test_disjoint_merchandise_and_shipping_rows_coexist(self):
        policy = self.make_policy(rules=[])
        merchandise = TaxRate.objects.create(
            policy=policy,
            tax_kind="cgst",
            rate=Decimal("9"),
            jurisdiction="IN",
            applies_to=["merchandise"],
            tax_code="standard",
        )
        shipping = TaxRate.objects.create(
            policy=policy,
            tax_kind="cgst",
            rate=Decimal("9"),
            jurisdiction="IN",
            applies_to=["shipping"],
            tax_code="standard",
        )
        for target in ("merchandise", "shipping"):
            TaxRate.objects.create(
                policy=policy,
                tax_kind="sgst",
                rate=Decimal("9"),
                applies_to=[target],
            )
        merchandise.full_clean()
        shipping.full_clean()
        self.assertEqual(policy.rates.count(), 4)
        method = ShippingMethod.objects.create(code="flat", name="Flat")
        ShippingRate.objects.create(
            method=method, amount=Decimal("118.00"), region="", postal_code_prefix=""
        )
        with TAX_ON:
            order = self.order()
        self.assertTrue(order.tax_lines.filter(order_item__isnull=False).exists())
        self.assertTrue(order.tax_lines.filter(order_item__isnull=True).exists())

    def test_overlapping_targets_for_the_same_component_are_refused(self):
        from django.core.exceptions import ValidationError

        policy = self.make_policy(rules=[_rule(tax_kind="cgst")])
        overlapping = TaxRate(
            policy=policy,
            tax_kind="cgst",
            rate=Decimal("5"),
            jurisdiction="IN",
            applies_to=["merchandise"],
            tax_code="standard",
        )
        with self.assertRaises(ValidationError):
            overlapping.full_clean()

    def test_the_same_kind_on_a_different_hsn_is_allowed(self):
        policy = self.make_policy(rules=[_rule(tax_kind="cgst", rate="9")])
        rate = TaxRate(
            policy=policy,
            tax_kind="cgst",
            rate=Decimal("5"),
            jurisdiction="IN",
            applies_to=["merchandise"],
            tax_code="standard",
            hsn_code="33",
        )
        rate.full_clean()
        rate.save()
        self.assertEqual(policy.rates.filter(tax_kind="cgst").count(), 2)


@override_settings(COD_ENABLED=True)
class FinalGatePinTests(TaxTestCase):
    """Pins for the final gate's named survivors."""

    def test_positional_conflict_mode_is_refused(self):
        self.make_policy()
        with TAX_ON:
            order = self.order()
        source = order.tax_lines.first()
        clone = OrderTaxLine(
            order=order,
            order_item=source.order_item,
            tax_kind="cess",
            jurisdiction=source.jurisdiction,
            rate=source.rate,
            taxable_base=source.taxable_base,
            tax_amount=Decimal("1.00"),
            currency=source.currency,
            policy_code=source.policy_code,
            policy_version=source.policy_version,
        )
        # positional: batch_size, ignore_conflicts, update_conflicts,
        # update_fields, unique_fields
        with self.assertRaises(TypeError):
            OrderTaxLine.objects.bulk_create(
                [clone], None, False, True, ["tax_amount"], ["id"]
            )

    def test_a_subset_refund_request_asks_only_that_items_tax(self):
        from orders.views.refund import refund_request_amount

        self.make_policy(
            rules=[_rule(tax_kind="vat", rate="18")],
            inclusive=False,
        )
        with TAX_ON:
            order = self.order()
        first = order.items.get()
        second = OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            price=Decimal("500.00"),
            quantity=1,
            subtotal=Decimal("500.00"),
        )
        OrderTaxLine.objects.create(
            order=order,
            order_item=second,
            tax_kind="vat",
            jurisdiction="IN",
            rate=Decimal("18.000"),
            taxable_base=Decimal("500.00"),
            tax_amount=Decimal("90.00"),
            currency="INR",
            inclusive=False,
            policy_code="p",
            policy_version="1",
        )
        self.assertEqual(refund_request_amount(order, [first.id]), Decimal("1180.00"))
        # Only the second item's own 90.00 tax, never the first item's 180.00.
        self.assertEqual(refund_request_amount(order, [second.id]), Decimal("590.00"))

    def _retry_mocks(self):
        from orders.checkout import placement as checkout_placement

        real = checkout_placement.create_order_row
        calls = []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                from django.db import IntegrityError

                raise IntegrityError("simulated order-number race")
            return real(*args, **kwargs)

        return checkout_placement, flaky, calls

    def test_the_retry_reuses_coupon_shipping_cod_and_tax(self):
        coupon = Coupon.objects.create(
            code="RETRYOFF",
            discount_type="fixed",
            discount_value=Decimal("100.00"),
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
        )
        method = ShippingMethod.objects.create(code="flat", name="Flat")
        ShippingRate.objects.create(
            method=method, amount=Decimal("49.00"), region="", postal_code_prefix=""
        )
        self.make_policy()
        checkout_placement, flaky, calls = self._retry_mocks()
        with TAX_ON:
            with mock.patch.object(
                checkout_placement, "create_order_row", side_effect=flaky
            ):
                with mock.patch.object(
                    checkout_placement,
                    "resolve_adapter_amount",
                    # A second resolution would get 49.00: the retry must reuse
                    # the pre-lock amount, never resolve again in the tx.
                    side_effect=[Decimal("77.00"), Decimal("49.00")],
                ) as resolver:
                    res = self.checkout(
                        coupon_code=coupon.code,
                        shipping_method="flat",
                        payment_method="cod",
                        idempotency_key="retry-key",
                    )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(calls), 2)
        self.assertEqual(resolver.call_count, 1)
        order = Order.objects.get(pk=res.data["id"])
        self.assertEqual(order.coupon_id, coupon.id)
        self.assertEqual(order.shipping_method_code, "flat")
        self.assertEqual(order.shipping_amount, Decimal("77.00"))
        self.assertEqual(order.payment_method, "cod")
        self.assertEqual(order.payment_status, "cod_pending")
        self.assertEqual(order.idempotency_key, "retry-key")
        self.assertEqual(order.tax_lines.count(), 4)

    def test_a_guest_retry_keeps_its_request_session(self):
        from django.test import Client

        guest = Client()
        self.seed_session_cart([(self.product, 1)], client=guest)
        self.make_policy()
        checkout_placement, flaky, calls = self._retry_mocks()
        with TAX_ON:
            with mock.patch.object(
                checkout_placement, "create_order_row", side_effect=flaky
            ):
                res = guest.post(
                    "/api/v1/store/orders/checkout/",
                    self.checkout_payload(guest_email="guest@example.com"),
                    format="json",
                    HTTP_IDEMPOTENCY_KEY="guest-retry",
                )
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(pk=res.data["id"])
        self.assertTrue(order.guest_token)
        self.assertEqual(len(calls), 2)

    def test_the_coupon_refusal_keeps_the_error_envelope_key(self):
        from rest_framework.test import APIRequestFactory

        from orders.views.checkout import apply_coupon

        # Call the view itself, not through the error middleware: the
        # middleware normalises an odd key back to "error", which would hide a
        # revert at the view line.
        request = APIRequestFactory().post(
            "/api/orders/apply-coupon/", {}, format="json"
        )
        response = apply_coupon(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.data), {"error"})
        self.assertEqual(response.data["error"], "Coupon code is required")


class OverlapRefusalTests(TaxTestCase):
    def test_overlapping_generic_rates_refuse_with_400_not_500(self):
        policy = self.make_policy(rules=[_rule(tax_kind="cgst", rate="9")])
        TaxRate.objects.create(
            policy=policy,
            tax_kind="cgst",
            rate=Decimal("5"),
            jurisdiction="IN",
            applies_to=["merchandise"],
            tax_code="standard",
        )
        with TAX_ON:
            res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_tied_hsn_rates_refuse_with_400_not_500(self):
        policy = self.make_policy(rules=[])
        for rate in ("9", "6"):
            TaxRate.objects.create(
                policy=policy,
                tax_kind="cgst",
                rate=Decimal(rate),
                jurisdiction="IN",
                applies_to=["merchandise"],
                tax_code="standard",
                hsn_code="3304",
            )
        with TAX_ON:
            res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_the_admin_formset_refuses_two_unsaved_overlapping_rows(self):
        import json

        from django.forms.models import inlineformset_factory

        from tax.admin import TaxRateFormSet

        policy = self.make_policy(rules=[])
        factory = inlineformset_factory(
            TaxPolicy,
            TaxRate,
            formset=TaxRateFormSet,
            fields=(
                "tax_kind",
                "rate",
                "jurisdiction",
                "applies_to",
                "tax_code",
                "hsn_code",
                "reverse_charge",
                "exempt",
                "exemption_reason",
            ),
            extra=2,
        )
        data = {
            "rates-TOTAL_FORMS": "2",
            "rates-INITIAL_FORMS": "0",
            "rates-MIN_NUM_FORMS": "0",
            "rates-MAX_NUM_FORMS": "1000",
        }
        for index in range(2):
            data.update(
                {
                    f"rates-{index}-tax_kind": "igst",
                    f"rates-{index}-rate": "9.00",
                    f"rates-{index}-jurisdiction": "IN",
                    f"rates-{index}-tax_code": "standard",
                    f"rates-{index}-applies_to": json.dumps(["merchandise"]),
                }
            )
        formset = factory(data, instance=policy)
        self.assertFalse(formset.is_valid())
        self.assertIn("overlap", str(formset.non_form_errors()))
        for index in range(2):
            data[f"rates-{index}-applies_to"] = json.dumps(["shipping", "merchandise"])
        formset = factory(data, instance=policy)
        self.assertFalse(formset.is_valid())
        self.assertEqual(
            formset.non_form_errors(),
            [
                "Two rates for the same component and tax code overlap on "
                "merchandise, shipping; make their targets disjoint "
                "(merchandise vs shipping)."
            ],
        )
        for name in ("tax_kind", "rate", "jurisdiction", "tax_code"):
            data[f"rates-2-{name}"] = data[f"rates-1-{name}"]
        data["rates-2-applies_to"] = json.dumps(["merchandise"])
        data["rates-TOTAL_FORMS"] = "3"
        data["rates-0-DELETE"] = "on"
        formset = factory(data, instance=policy)
        self.assertFalse(formset.is_valid())
        self.assertIn("overlap on merchandise;", formset.non_form_errors()[0])

        data["rates-2-tax_code"] = "reduced"
        formset = factory(data, instance=policy)
        self.assertTrue(formset.is_valid(), formset.errors)
        data["rates-2-tax_code"] = "standard"
        data["rates-2-tax_kind"] = "cess"
        formset = factory(data, instance=policy)
        self.assertTrue(formset.is_valid(), formset.errors)

        data["rates-2-tax_kind"] = data["rates-1-tax_kind"]
        data["rates-2-hsn_code"] = "3304"
        formset = factory(data, instance=policy)
        self.assertTrue(formset.is_valid(), formset.errors)

        data["rates-2-hsn_code"] = ""
        data["rates-2-tax_kind"] = data["rates-1-tax_kind"].upper()
        formset = factory(data, instance=policy)
        self.assertFalse(formset.is_valid())


class BulkCreateGuardTests(TaxTestCase):
    """Every conflict/rewrite keyword is refused on its own, not just combined."""

    def setUp(self):
        super().setUp()
        self.make_policy()
        with TAX_ON:
            self.order_row = self.order()
        self.snapshot = self.order_row.tax_lines.first()

    def _clone(self):
        source = self.snapshot
        return OrderTaxLine(
            order=self.order_row,
            order_item=source.order_item,
            tax_kind=source.tax_kind,
            jurisdiction=source.jurisdiction,
            rate=source.rate,
            taxable_base=source.taxable_base,
            tax_amount=Decimal("0.00"),
            currency=source.currency,
            policy_code=source.policy_code,
            policy_version=source.policy_version,
        )

    def test_an_allowed_bulk_create_keeps_its_keywords(self):
        with self.assertRaisesMessage(ValueError, "Batch size must be"):
            OrderTaxLine.objects.bulk_create([self._clone()], batch_size=0)

    def test_update_conflicts_alone_is_refused(self):
        with self.assertRaises(TypeError):
            OrderTaxLine.objects.bulk_create([self._clone()], update_conflicts=True)

    def test_update_fields_alone_is_refused(self):
        with self.assertRaises(TypeError):
            OrderTaxLine.objects.bulk_create(
                [self._clone()], update_fields=["tax_amount"]
            )

    def test_unique_fields_alone_is_refused(self):
        with self.assertRaises(TypeError):
            OrderTaxLine.objects.bulk_create([self._clone()], unique_fields=["id"])

    def test_a_positional_batch_size_is_forwarded(self):
        OrderTaxLine.objects.bulk_create([self._clone()], 10)
        self.assertEqual(self.order_row.tax_lines.count(), 3)


@override_settings(COD_ENABLED=True)
@TAX_ON
class CheckoutFieldPinsTests(TaxTestCase):
    """The pre-existing order columns around the tax call stay written."""

    def test_the_order_row_keeps_the_validated_payload_and_its_number(self):
        self.make_policy()
        order = self.order()
        self.assertTrue(order.order_number)
        self.assertEqual(order.full_name, "Buyer Person")
        self.assertEqual(order.phone, "9876543210")
        self.assertEqual(order.address, "12 Rose Lane")
        self.assertEqual(order.city, "Mumbai")
        self.assertEqual(order.state, "Maharashtra")
        self.assertEqual(order.pincode, "400001")
        self.assertEqual(order.payment_method, "prepaid")

    def test_a_cod_order_keeps_its_method_beside_its_payment_state(self):
        self.make_policy()
        res = self.checkout(payment_method="cod")
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(pk=res.data["id"])
        self.assertEqual(order.payment_method, "cod")
        self.assertEqual(order.payment_status, "cod_pending")


class ReturnCumulativeTaxTests(TaxTestCase):
    def _return(self, order, item, quantity, status="requested"):
        request = ReturnRequest.objects.create(
            order=order, reason_code="changed_mind", status=status
        )
        ReturnRequestLine.objects.create(
            return_request=request, order_item=item, quantity_returned=quantity
        )
        return request

    def test_split_returns_of_one_item_never_over_refund_its_tax(self):
        from orders.tax import refund_tax_share

        order = Order.objects.create(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("0.05"),
            tax_amount=Decimal("0.02"),
            tax_inclusive=False,
        )
        item = OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            price=Decimal("0.01"),
            quantity=3,
            subtotal=Decimal("0.03"),
        )
        OrderTaxLine.objects.create(
            order=order,
            order_item=item,
            tax_kind="gst",
            jurisdiction="IN",
            rate=Decimal("18.000"),
            taxable_base=Decimal("0.03"),
            tax_amount=Decimal("0.02"),
            currency="INR",
            inclusive=False,
            policy_code="p",
            policy_version="1",
        )
        request = self._return(order, item, 1)
        line = request.lines.get()
        self.assertEqual(
            refund_tax_share(order=order, lines=[line], prior_by_item={}),
            Decimal("0.01"),
        )
        # The same line re-read after one unit was already returned: the
        # rounded cumulative share adds nothing for the second unit.
        self.assertEqual(
            refund_tax_share(order=order, lines=[line], prior_by_item={item.pk: 1}),
            Decimal("0.00"),
        )

    def test_refund_amount_for_return_reads_prior_returns(self):
        order = Order.objects.create(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("0.05"),
            tax_amount=Decimal("0.02"),
            tax_inclusive=False,
        )
        item = OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            price=Decimal("0.01"),
            quantity=3,
            subtotal=Decimal("0.03"),
        )
        OrderTaxLine.objects.create(
            order=order,
            order_item=item,
            tax_kind="gst",
            jurisdiction="IN",
            rate=Decimal("18.000"),
            taxable_base=Decimal("0.03"),
            tax_amount=Decimal("0.02"),
            currency="INR",
            inclusive=False,
            policy_code="p",
            policy_version="1",
        )
        first = self._return(order, item, 1, status="closed")
        self.assertEqual(refund_amount_for_return(first), Decimal("0.02"))
        second = self._return(order, item, 1)
        # The closed prior return already took its rounded paisa: this one
        # adds none.
        self.assertEqual(refund_amount_for_return(second), Decimal("0.01"))


class RetryFieldPinsTests(TaxTestCase):
    def setUp(self):
        super().setUp()
        self.make_policy()

    def _flaky_row(self, failures):
        from orders.checkout import placement as checkout_placement

        real = checkout_placement.create_order_row
        calls = []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) <= failures:
                from django.db import IntegrityError

                raise IntegrityError("simulated order-number race")
            return real(*args, **kwargs)

        return checkout_placement, flaky, calls

    def test_the_retry_keeps_the_idempotency_key(self):
        checkout_placement, flaky, calls = self._flaky_row(1)
        with TAX_ON:
            with mock.patch.object(
                checkout_placement, "create_order_row", side_effect=flaky
            ):
                res = self.checkout(idempotency_key="retry-key")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(calls), 2)
        order = Order.objects.get(pk=res.data["id"])
        self.assertEqual(order.idempotency_key, "retry-key")
        self.assertEqual(order.tax_amount, Decimal("152.54"))

    def test_a_second_race_on_the_retry_answers_409(self):
        checkout_placement, flaky, calls = self._flaky_row(2)
        with TAX_ON:
            with mock.patch.object(
                checkout_placement, "create_order_row", side_effect=flaky
            ):
                res = self.checkout()
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(len(calls), 2)
        self.assertEqual(Order.objects.count(), 0)


class CheckoutTaxFailureTests(TaxTestCase):
    def test_an_unknown_configured_regime_is_a_refusal_not_a_crash(self):
        self.make_policy()
        with TAX_ON, override_settings(TAX_REGIME="NOPE"):
            res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_a_policy_naming_an_unknown_regime_is_a_refusal(self):
        self.make_policy(regime="NOPE")
        with TAX_ON:
            res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_a_keyed_replay_survives_a_withdrawn_policy(self):
        policy = self.make_policy()
        with TAX_ON:
            first = self.checkout(idempotency_key="replay-key")
            self.assertEqual(first.status_code, 201, first.data)
            policy.delete()
            again = self.checkout(idempotency_key="replay-key")
        self.assertEqual(again.data["id"], first.data["id"], again.data)
        self.assertEqual(Order.objects.count(), 1)


class RepeatedRefundRequestTaxTests(TaxTestCase):
    def test_an_item_already_refunded_by_request_adds_no_tax_again(self):
        from orders.models import Refund, RefundRequest
        from orders.tax import refund_tax_portion

        order = Order.objects.create(
            user=self.buyer,
            full_name="B",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("5000.00"),
            tax_amount=Decimal("90.00"),
        )
        item = OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            price=Decimal("500.00"),
            quantity=1,
            subtotal=Decimal("500.00"),
            tax_amount=Decimal("90.00"),
        )
        OrderTaxLine.objects.create(
            order=order,
            order_item=item,
            tax_kind="igst",
            rate=Decimal("18"),
            taxable_base=Decimal("500.00"),
            tax_amount=Decimal("90.00"),
            currency="INR",
            inclusive=False,
            tax_code="standard",
            policy_code="p",
            policy_version="1",
        )
        first = RefundRequest.objects.create(
            order=order, reason="r", items=[item.pk], status="approved"
        )
        second = RefundRequest.objects.create(order=order, reason="r", items=[item.pk])
        for request, expected in ((first, "90.00"), (second, "0.00")):
            refund = Refund(
                order=order,
                amount=Decimal("590.00"),
                idempotency_key=f"refund-request-{request.pk}",
            )
            self.assertEqual(refund_tax_portion(order, refund), Decimal(expected))
