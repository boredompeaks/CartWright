"""Checkout/refund integration of the policy-driven tax seam.

The pure arithmetic is pinned in ``tax/tests.py``; here the pins are the order
rows: the frozen snapshot, its reconciliation with ``total_amount``, the
refusal (never a zero) when a rate cannot be resolved, and refunds reading the
snapshot instead of re-quoting.
"""

from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from common.testing import ApiTestCase
from orders import tax as orders_tax_module
from orders.models import (
    Order,
    OrderTaxLine,
    Refund,
    ReturnRequest,
    ReturnRequestLine,
)
from orders.returns import refund_amount_for_return
from orders.tax import assert_order_tax_reconciles
from tax import policy as tax_policy_module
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
    inclusive=True,
    **overrides,
):
    values = {
        "tax_kind": tax_kind,
        "rate": Decimal(rate),
        "jurisdiction": "IN",
        "inclusive": inclusive,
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
        from orders.models import Coupon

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
        bases = sum(
            (line.taxable_base for line in order.tax_lines.all()), Decimal("0.00")
        )
        # Both components share the same 900.00 discounted base.
        self.assertEqual(bases, Decimal("1800.00"))
        # 900.00 inclusive at 18% = 137.29 (68.64 + 68.64 rounded per kind).
        self.assertEqual(order.tax_amount, Decimal("137.28"))

    def test_shipping_taxability_always_taxes_the_delivery_charge(self):
        from shipping.models import ShippingMethod, ShippingRate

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
        from shipping.models import ShippingMethod, ShippingRate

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


@TAX_ON
class ExclusiveCheckoutTests(TaxTestCase):
    def test_exclusive_tax_is_added_to_the_total_and_the_gateway_amount(self):
        self.make_policy(
            rules=[_rule(tax_kind="vat", rate="18", inclusive=False)],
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
                rules=[_rule(tax_kind="vat", rate="18", inclusive=False)],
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
        self.assertIn("no tax policy", str(res.data))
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
        self.assertIn("no tax rule", str(res.data))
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
            rules=[_rule(tax_kind="vat", rate="18", inclusive=False)],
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
            rules=[_rule(tax_kind="vat", rate="18", inclusive=False)],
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
            rules=[_rule(tax_kind="vat", rate="18", inclusive=False)],
            inclusive=False,
        )
        order = self.order()
        item = order.items.get()
        request = self._return(order, item, 2)
        # A completing return keeps the remaining-balance rule: total is 1180.
        self.assertIsNone(refund_amount_for_return(request))

    def test_refund_allocation_never_re_quotes_tax(self):
        self.make_policy(
            rules=[_rule(tax_kind="vat", rate="18", inclusive=False)],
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
            rules=[_rule(tax_kind="vat", rate="18", inclusive=False)],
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
            from tax import regimes

            regimes._REGISTRY.pop("GCC-VAT", None)

    def test_an_unregistered_regime_is_refused_by_the_table(self):
        from django.core.exceptions import ValidationError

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
        from django.core.exceptions import ValidationError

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
        from django.core.exceptions import ValidationError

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
