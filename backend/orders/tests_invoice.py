"""GST invoices: printed values are the stored ones, numbering is consecutive."""

from decimal import Decimal
from unittest import mock

from django.db.models import Q
from django.test import override_settings
from django.urls import reverse

from orders import invoices as invoices_module
from orders.invoices import InvoiceUnavailable, issue_invoice
from orders.models import Invoice, Order
from tax.models import TaxRate

from .tests_tax import TAX_ON, TaxTestCase

SELLER = override_settings(
    TAX_SELLER_NAME="Sample Traders",
    TAX_SELLER_ADDRESS="1 Example Road, Bengaluru 560001",
    TAX_SELLER_GSTIN="29ABCDE1234F1Z5",
)


@TAX_ON
@SELLER
class InvoiceTests(TaxTestCase):
    def setUp(self):
        super().setUp()
        self.make_policy()

    def confirmed_order(self, **changes):
        order = self.order()
        changes = {"status": "confirmed", "payment_status": "captured", **changes}
        for field, value in changes.items():
            setattr(order, field, value)
        order.save(update_fields=list(changes))
        return order

    def download(self, order):
        url = reverse("v1:store:order-invoice", args=[order.pk])
        return self.client.get(url)

    def test_owner_downloads_a_pdf_of_the_stored_amounts(self):
        order = self.confirmed_order()
        before = Order.objects.filter(pk=order.pk).values().get()
        response = self.download(order)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF-"))
        data = Invoice.objects.get(order=order).data
        self.assertEqual(data["total"], "1000.00")
        self.assertEqual(data["tax_total"], "152.54")
        self.assertEqual(data["lines"][0]["taxable"], "847.46")
        self.assertEqual(data["lines"][0]["hsn"], "33049910")
        self.assertEqual(
            data["lines"][0]["taxes"],
            [
                {"kind": "CGST", "rate": "9%", "amount": "76.27"},
                {"kind": "SGST", "rate": "9%", "amount": "76.27"},
            ],
        )
        self.assertEqual(Order.objects.filter(pk=order.pk).values().get(), before)

    def test_numbers_are_consecutive_and_a_second_issue_reuses_the_first(self):
        first = issue_invoice(self.confirmed_order())
        self.seed_session_cart([(self.product, 1)])
        second = issue_invoice(self.confirmed_order())
        self.assertEqual((first.sequence, second.sequence), (1, 2))
        self.assertLessEqual(len(second.number), 16)
        self.assertEqual(issue_invoice(first.order).pk, first.pk)
        self.assertEqual(Invoice.objects.count(), 2)

    def test_a_number_taken_meanwhile_is_retried(self):
        first = issue_invoice(self.confirmed_order())
        self.seed_session_cart([(self.product, 1)])
        order = self.confirmed_order()
        real = invoices_module.Max
        calls = []

        def stale_once(field):
            calls.append(field)
            # The first read misses the invoice that already holds number 1.
            return real(field, filter=Q(pk=0)) if len(calls) == 1 else real(field)

        with mock.patch.object(invoices_module, "Max", stale_once):
            second = issue_invoice(order)
        self.assertEqual((first.sequence, second.sequence), (1, 2))

    def test_an_issued_invoice_does_not_change_with_the_order(self):
        order = self.confirmed_order()
        invoice = issue_invoice(order)
        Order.objects.filter(pk=order.pk).update(full_name="Someone Else")
        self.assertEqual(
            issue_invoice(order).data["recipient"]["name"],
            invoice.data["recipient"]["name"],
        )

    def test_customer_text_is_not_read_as_markup(self):
        order = self.confirmed_order(full_name="<img src='/etc/passwd'/> & <b>")
        self.assertEqual(self.download(order).status_code, 200)

    def assert_refused(self, order, message):
        with self.assertRaisesMessage(InvoiceUnavailable, message):
            issue_invoice(order)
        self.assertEqual(Invoice.objects.count(), 0)

    def test_pending_order_is_refused(self):
        self.assertEqual(self.download(self.order()).status_code, 409)
        self.assertEqual(Invoice.objects.count(), 0)

    def test_missing_seller_details_are_refused(self):
        order = self.confirmed_order()
        with override_settings(TAX_SELLER_GSTIN=""):
            self.assert_refused(order, "GSTIN are not set")

    def test_untaxed_order_is_refused(self):
        with override_settings(TAX_POLICY_ENABLED=False):
            order = self.confirmed_order()
        self.assert_refused(order, "no GST record")

    def test_text_the_pdf_font_cannot_print_is_refused(self):
        order = self.confirmed_order(full_name="आशा")
        self.assert_refused(order, "cannot print")

    def test_a_total_that_disagrees_with_the_tax_record_is_refused(self):
        order = self.confirmed_order(total_amount=Decimal("999.00"))
        self.assert_refused(order, "reconcile")

    def test_another_users_order_is_a_404(self):
        order = self.confirmed_order()
        self.make_user("other")
        _, token = self.api_login("other")
        url = reverse("v1:store:order-invoice", args=[order.pk])
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_guest_token_opens_only_that_order(self):
        order = self.confirmed_order()
        Order.objects.filter(pk=order.pk).update(
            user=None, guest_email="g@example.com", guest_token="t" * 43
        )
        url = reverse("v1:store:order-invoice", args=[order.pk])
        self.auth(None)
        self.assertEqual(self.client.get(url).status_code, 404)
        response = self.client.get(url, HTTP_X_GUEST_ORDER_TOKEN="t" * 43)
        self.assertEqual(response.status_code, 200)

    def test_confirmed_but_unpaid_order_is_not_invoiced(self):
        order = self.confirmed_order(payment_status="pending")
        self.assert_refused(order, "invoiceable state")

    def test_exempt_supply_is_a_bill_of_supply(self):
        TaxRate.objects.all().update(exempt=True)
        data = issue_invoice(self.confirmed_order()).data
        self.assertEqual(data["title"], "Bill of Supply")
        self.assertEqual(data["lines"][0]["taxes"][0]["rate"], "exempt")
        self.assertEqual(data["lines"][0]["amount"], data["total"])
