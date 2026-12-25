"""What the customer is shown of the frozen tax snapshot: API, emails, export."""

from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from orders.models import Coupon, Refund
from orders.tests_tax import TAX_ON, TaxTestCase, _rule
from shipping.models import ShippingMethod, ShippingRate
from tax.models import TaxRate

ORDER_EMAILS = (
    "order_confirmation",
    "order_shipped",
    "order_delivered",
    "order_cancelled",
    "return_approved",
    "return_received",
)
EXPORT_URL = "/api/v1/account/account/export/"


class _DisplayCase(TaxTestCase):
    def setUp(self):
        super().setUp()
        self.method = ShippingMethod.objects.create(code="flat", name="Flat")
        ShippingRate.objects.create(
            method=self.method,
            amount=Decimal("100.00"),
            region="",
            postal_code_prefix="",
        )
        Coupon.objects.create(
            code="LESS100",
            discount_type="fixed",
            discount_value=Decimal("100.00"),
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
        )

    def place(self):
        """The account's order: 1000.00 of goods, 100.00 off, 100.00 shipping."""
        self.seed_session_cart([])
        res = self.checkout(coupon_code="LESS100", shipping_method="flat")
        self.assertEqual(res.status_code, 201, res.data)
        return res.data, self.buyer.orders.get(pk=res.data["id"])

    def emails(self, order):
        return {
            name: render_to_string(f"emails/{name}.txt", {"order": order})
            for name in ORDER_EMAILS
        }

    def reads(self, order):
        detail = self.client.get(f"/api/v1/store/orders/{order.pk}/").json()
        listed = self.client.get("/api/v1/store/orders/").json()["results"][0]
        export = self.client.get(EXPORT_URL).json()["orders"][0]
        return detail, listed, export


@TAX_ON
class ExclusiveTaxDisplayTests(_DisplayCase):
    COMPONENTS = [
        {"tax_kind": "cgst", "rate": "9", "amount": "90.00"},
        {"tax_kind": "sgst", "rate": "9", "amount": "90.00"},
    ]

    def setUp(self):
        super().setUp()
        self.make_policy(inclusive=False, shipping_taxability="always")

    def test_every_read_shows_the_frozen_components(self):
        created, order = self.place()
        # A later rate change must not move what the customer is shown.
        TaxRate.objects.update(rate=Decimal("14"))
        detail, listed, export = self.reads(order)
        for body in (created, detail, listed, export):
            self.assertEqual(body["tax_components"], self.COMPONENTS)
            self.assertEqual(body["total_amount"], "1180.00")
        self.assertEqual(export["tax_amount"], "180.00")
        self.assertIs(export["tax_inclusive"], False)
        self.assertEqual(export["items"][0]["tax_amount"], "162.00")

    def test_email_lines_add_up_to_the_total(self):
        _, order = self.place()
        expected = (
            "Subtotal: 1000.00 INR\n"
            "Discount: -100.00 INR\n"
            "Shipping: 100.00 INR\n"
            "CGST (9%): 90.00 INR\n"
            "SGST (9%): 90.00 INR\n"
            "Total: 1180.00\n"
        )
        for name, body in self.emails(order).items():
            with self.subTest(name):
                self.assertIn(expected, body)
                self.assertNotIn("includes tax", body)

    def test_a_refunded_order_keeps_its_tax_and_shows_the_refunded_share(self):
        _, order = self.place()
        Refund.objects.create(
            order=order,
            amount=Decimal("590.00"),
            tax_amount=Decimal("90.00"),
            status=Refund.Status.PROCESSED,
        )
        export = self.client.get(EXPORT_URL).json()["orders"][0]
        self.assertEqual(export["tax_amount"], "180.00")
        self.assertEqual(export["refunds"][0]["amount"], "590.00")
        self.assertEqual(export["refunds"][0]["tax_amount"], "90.00")

    def test_a_page_of_taxed_orders_reads_the_snapshot_once(self):
        _, order = self.place()
        self.cart_data = self.seed_session_cart([(self.product, 1)])
        self.assertEqual(self.checkout().status_code, 201)
        with CaptureQueriesContext(connection) as captured:
            res = self.client.get("/api/v1/store/orders/")
        self.assertEqual(len(res.json()["results"]), 2)
        reads = [q for q in captured if "orders_ordertaxline" in q["sql"]]
        self.assertEqual(len(reads), 1)

    def test_the_export_reads_the_snapshot_once_for_all_orders(self):
        self.place()
        self.cart_data = self.seed_session_cart([(self.product, 1)])
        self.assertEqual(self.checkout().status_code, 201)
        with CaptureQueriesContext(connection) as captured:
            res = self.client.get(EXPORT_URL)
        self.assertEqual(len(res.json()["orders"]), 2)
        reads = [q for q in captured if "orders_ordertaxline" in q["sql"]]
        self.assertEqual(len(reads), 1)


@TAX_ON
class TaxNameEscapingTests(_DisplayCase):
    def assert_escaping(self, inclusive, tag):
        self.make_policy(inclusive=inclusive, rules=[_rule(tax_kind="a&b", rate="18")])
        _, order = self.place()
        for name, body in self.emails(order).items():
            with self.subTest(name):
                self.assertIn("\nA&B (18%): ", body)
        html = Template(f"{{% load order_tax %}}{{{{ order|{tag} }}}}")
        self.assertIn("A&amp;B (18%)", html.render(Context({"order": order})))

    def test_exclusive_tax_names_are_escaped_only_in_html(self):
        self.assert_escaping(False, "tax_before_total")

    def test_inclusive_tax_names_are_escaped_only_in_html(self):
        self.assert_escaping(True, "tax_after_total")


@TAX_ON
class InclusiveTaxDisplayTests(_DisplayCase):
    def setUp(self):
        super().setUp()
        self.make_policy(rules=[_rule(tax_kind="vat", rate="18")])

    def test_reads_show_the_component_without_moving_the_total(self):
        created, order = self.place()
        detail, listed, export = self.reads(order)
        # 900.00 net goods + 100.00 shipping; 152.54 is inside goods and shipping.
        for body in (created, detail, listed, export):
            self.assertEqual(body["total_amount"], "1000.00")
            self.assertEqual(
                body["tax_components"],
                [{"tax_kind": "vat", "rate": "18", "amount": "152.54"}],
            )
        self.assertIs(export["tax_inclusive"], True)

    def test_emails_note_the_tax_after_the_total(self):
        _, order = self.place()
        for name, body in self.emails(order).items():
            with self.subTest(name):
                self.assertIn(
                    "Total: 1000.00\nThe total includes tax:\nVAT (18%): 152.54 INR\n",
                    body,
                )
                self.assertNotIn("Subtotal", body)


class UntaxedDisplayTests(_DisplayCase):
    def test_reads_carry_no_tax_keys_beyond_the_existing_ones(self):
        created, order = self.place()
        detail, listed, export = self.reads(order)
        for body in (created, detail, listed):
            self.assertNotIn("tax_components", body)
            self.assertEqual(body["tax_amount"], "0.00")
        self.assertEqual([k for k in export if "tax" in k], [])
        self.assertEqual([k for k in export["items"][0] if "tax" in k], [])

    def test_email_bodies_are_unchanged(self):
        _, order = self.place()
        bodies = self.emails(order)
        self.assertEqual(
            bodies["order_cancelled"],
            "Your order was cancelled.\n\n"
            f"Order number: {order.order_number}\n"
            "Total: 1000.00\n\n"
            "Track your orders at /orders/\n\n",
        )
        for name, body in bodies.items():
            with self.subTest(name):
                self.assertIn("\nTotal: 1000.00\n", body)
                self.assertNotIn("tax", body)
                self.assertNotIn("Subtotal", body)
