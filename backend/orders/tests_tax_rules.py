"""Tax configuration refusals and refund-tax bounds, with literal oracles."""

from datetime import date
from decimal import Decimal

from django.contrib import admin
from django.contrib.auth.models import User
from django.core import checks
from django.core.exceptions import ValidationError
from django.test import RequestFactory, override_settings, tag

from ops.services import _net_paid_orders, get_stats
from orders.models import Order, OrderTaxLine, ReturnRequest, ReturnRequestLine
from orders.returns import _refund_key, issue_refund_for_return
from orders.tax import refund_tax_portion
from orders.tests_refund_tax import TaxedOrderMixin, add_item, taxes
from orders.tests_refunds import RefundTestBase
from orders.tests_tax import TAX_ON, TaxTestCase, _rule
from tax.models import TaxPolicy
from tax.policy import InvalidTaxInput
from tax.regimes import get_regime, standard_rule


@TAX_ON
@tag("orders")
class TaxConfigurationTests(TaxTestCase):
    def assert_refused(self, **checkout):
        res = self.checkout(**checkout)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(Order.objects.count(), 0)
        return res

    def test_the_policy_decides_that_tax_is_added_on_top(self):
        self.make_policy(inclusive=False)

        order = self.order()

        self.assertEqual(str(order.total_amount), "1180.00")
        self.assertEqual(str(order.tax_amount), "180.00")

    def test_one_half_of_an_intra_state_rate_is_refused(self):
        self.make_policy(rules=[_rule("cgst")])

        self.assert_refused()

    def test_overlapping_policies_of_one_scope_are_refused(self):
        self.make_policy(version="1")
        self.make_policy(code="later", version="2", effective_from=date(2026, 3, 1))

        self.assert_refused()

    def test_saving_an_overlapping_policy_is_refused(self):
        first = self.make_policy(effective_to=date(2026, 5, 31))
        clash = TaxPolicy(
            regime="IN-GST",
            code="next",
            version="1",
            currency="INR",
            effective_from=date(2026, 5, 31),
        )

        with self.assertRaises(ValidationError) as caught:
            clash.full_clean()

        self.assertEqual(list(caught.exception.message_dict), ["effective_from"])
        clash.effective_from = date(2026, 6, 1)
        clash.full_clean()
        first.full_clean()

    def test_a_misspelled_state_is_refused_on_the_state_field(self):
        self.make_policy()

        res = self.assert_refused(state="Karnatka")

        self.assertIn("state", res.data["details"])
        self.assertEqual(
            res.data["error"], "Enter a recognised state or union territory."
        )

    def test_state_codes_and_aliases_price(self):
        self.make_policy()

        res = self.checkout(state="Jammu & Kashmir")

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            set(OrderTaxLine.objects.values_list("place_of_supply", flat=True)),
            {"IN-JK"},
        )

    def test_a_coupon_covering_the_total_leaves_no_tax(self):
        self.make_policy(discount_basis="after_tax")
        self.make_coupon(code="ALL", discount_value="100")

        res = self.checkout(coupon_code="ALL")

        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get()
        self.assertEqual(
            (str(order.total_amount), str(order.tax_amount)), ("0.00", "0.00")
        )

    def test_the_admin_refuses_to_save_half_a_rate(self):
        self.client.force_authenticate(None)
        self.client.force_login(User.objects.create_superuser("boss", "b@x.com", "p"))
        form = {
            "regime": "IN-GST",
            "code": "half",
            "version": "1",
            "currency": "INR",
            "inclusive": "on",
            "rounding_scope": "line",
            "rounding_mode": "half_up",
            "discount_basis": "before_tax",
            "shipping_taxability": "never",
            "price_display": "inclusive",
            "effective_from": "2026-01-01",
            "rates-TOTAL_FORMS": "1",
            "rates-INITIAL_FORMS": "0",
            "rates-MIN_NUM_FORMS": "0",
            "rates-MAX_NUM_FORMS": "1000",
            "rates-0-tax_kind": "cgst",
            "rates-0-rate": "9",
            "rates-0-tax_code": "standard",
            "rates-0-applies_to": '["merchandise"]',
        }

        res = self.client.post("/admin/tax/taxpolicy/add/", form)

        self.assertContains(res, "add the sgst component")
        self.assertFalse(TaxPolicy.objects.exists())

    def test_the_product_admin_offers_the_tax_keys(self):
        request = RequestFactory().get("/")
        request.user = User.objects.create_superuser("boss", "b@x.com", "p")
        model_admin = admin.site._registry[type(self.product)]

        fields = model_admin.get_form(request, self.product).base_fields

        self.assertTrue({"tax_code", "hsn_code"} <= set(fields))


@tag("orders")
class TaxSettingsCheckTests(TaxTestCase):
    def errors(self):
        return [e.msg for e in checks.run_checks() if e.id == "tax.E001"]

    @override_settings(
        TAX_POLICY_ENABLED=True, TAX_DEFAULT_COUNTRY="", TAX_SELLER_JURISDICTION=""
    )
    def test_tax_on_without_a_seller_place_is_an_error(self):
        self.assertEqual(len(self.errors()), 2)

    @override_settings(TAX_POLICY_ENABLED=False, TAX_DEFAULT_COUNTRY="")
    def test_tax_off_needs_nothing(self):
        self.assertEqual(self.errors(), [])

    @override_settings(
        TAX_POLICY_ENABLED=True,
        TAX_REGIME="IN_GST",
        TAX_DEFAULT_COUNTRY="IN",
        TAX_SELLER_JURISDICTION="IN-KA",
    )
    def test_tax_on_with_a_mistyped_regime_is_an_error(self):
        self.assertIn("tax.E002", [e.id for e in checks.run_checks()])


@tag("orders")
class TaxEngineGuardTests(TaxTestCase):
    def test_an_exclusive_regime_policy_makes_every_rule_exclusive(self):
        policy = get_regime("IN-GST").build_policy(
            code="c",
            version="1",
            place_of_supply="IN",
            inclusive=False,
            rules=[standard_rule("igst", Decimal("18"), "IN")],
        )

        self.assertFalse(policy.rules[0].inclusive)

    def test_a_negative_rate_is_refused(self):
        with self.assertRaises(InvalidTaxInput) as caught:
            standard_rule("igst", Decimal("-100"), "IN")

        self.assertEqual(str(caught.exception), "a tax rate cannot be negative")

    def test_padded_places_still_overlap(self):
        self.make_policy(place=" IN-KA ")
        clash = TaxPolicy(
            regime="IN-GST",
            code="next",
            version="1",
            currency="INR",
            place_of_supply="IN-KA",
            effective_from=date(2026, 1, 1),
        )

        with self.assertRaises(ValidationError):
            clash.full_clean()

    def test_both_halves_of_the_merged_union_territory_are_dh(self):
        gst = get_regime("IN-GST")
        for name in ("Dadra and Nagar Haveli", "Daman & Diu", "DD", "DN"):
            self.assertEqual(gst.normalise_region(name), "DH", name)


@tag("orders")
class RefundTaxBoundTests(TaxedOrderMixin, RefundTestBase):
    def mixed_order(self):
        """1118.00 paid: 118.00 carrying 18.00 tax, 1000.00 exempt."""
        order = self.taxed_order(total="1118.00", tax="18.00")
        product = self.make_product(name="P", price="100.00")
        add_item(order, product, subtotal="100.00", tax="18.00")
        exempt = add_item(order, product, subtotal="1000.00", tax="0.00")
        return order, exempt

    def test_no_refund_row_holds_more_tax_than_its_amount_can(self):
        order, exempt = self.mixed_order()
        self.gateway()
        self.assertEqual(self.refund(order, amount="117.00").status_code, 201)
        returned = ReturnRequest.objects.create(
            order=order, reason_code="changed_mind", status="closed"
        )
        ReturnRequestLine.objects.create(
            return_request=returned, order_item=exempt, quantity_returned=1
        )

        issue_refund_for_return(returned, request=self.request_by(self.finance))

        self.assertEqual(taxes(order), ["1.88", "15.96"])
        self.assertEqual(str(get_stats()["revenue"]), "0.84")

        self.assertEqual(self.refund(order, amount="1.00").status_code, 201)

        self.assertEqual(taxes(order), ["1.88", "15.96", "0.16"])
        self.assertEqual(str(get_stats()["revenue"]), "0.00")

    def test_a_small_refund_naming_a_taxed_item_takes_only_what_fits(self):
        order, exempt = self.mixed_order()
        taxed = order.items.exclude(pk=exempt.pk).get()
        returned = ReturnRequest.objects.create(
            order=order, reason_code="changed_mind", status="closed"
        )
        ReturnRequestLine.objects.create(
            return_request=returned, order_item=taxed, quantity_returned=1
        )
        refund = order.refunds.model(
            order=order,
            amount=Decimal("1.00"),
            idempotency_key=_refund_key(returned),
        )

        self.assertEqual(str(refund_tax_portion(order, refund)), "0.16")

    def test_a_later_return_does_not_count_as_prior(self):
        order = self.taxed_order(total="1000.00", tax="0.10")
        product = self.make_product(name="P", price="100.00")
        item = add_item(order, product, subtotal="30.00", tax="0.10", quantity=3)
        returns = []
        for _ in range(2):
            returned = ReturnRequest.objects.create(
                order=order, reason_code="changed_mind", status="closed"
            )
            ReturnRequestLine.objects.create(
                return_request=returned, order_item=item, quantity_returned=1
            )
            returns.append(returned)
        refund = order.refunds.model(
            order=order,
            amount=Decimal("10.00"),
            idempotency_key=_refund_key(returns[0]),
        )

        self.assertEqual(str(refund_tax_portion(order, refund)), "0.03")

    def test_a_stale_full_save_keeps_the_frozen_tax(self):
        order = self.captured_order()
        stale = Order.objects.get(pk=order.pk)
        Order.objects.filter(pk=order.pk).update(
            tax_amount=Decimal("18.00"), tax_inclusive=False
        )

        stale.save()

        order.refresh_from_db()
        self.assertEqual((str(order.tax_amount), order.tax_inclusive), ("18.00", False))

    def test_resettling_a_full_refund_keeps_its_own_tax(self):
        order = self.taxed_order()
        self.gateway()
        self.assertEqual(self.refund(order).status_code, 201)
        refund = order.refunds.get()

        self.assertEqual(str(refund_tax_portion(order, refund)), "180.00")

    def test_the_revenue_aggregate_reads_refunds_once_per_order(self):
        sql = str(_net_paid_orders(Order.objects.all()).query)

        self.assertEqual(sql.count('FROM "orders_refund"'), 1)
