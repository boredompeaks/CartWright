"""GST credit notes: stored refund figures, split so that they add back."""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from ops.models import InvoiceSettings
from orders.credit_notes import _allocate, _named_lines, issue_credit_notes
from orders.invoices import InvoiceUnavailable, issue_invoice
from orders.models import (
    CreditNote,
    Refund,
    RefundRequest,
    RefundRequestStatus,
    ReturnRequest,
    ReturnRequestLine,
)

from .tests_tax import TAX_ON, TaxTestCase


@TAX_ON
class CreditNoteTests(TaxTestCase):
    def setUp(self):
        super().setUp()
        self.make_policy()
        InvoiceSettings.objects.create(
            name="Sample Traders",
            address="1 Example Road",
            gstin="29ABCDE1234F1Z5",
        )
        self.order_row = self.order()
        self.order_row.status = "confirmed"
        self.order_row.payment_status = "captured"
        self.order_row.save(update_fields=["status", "payment_status"])

    def refund(self, amount, tax, ref="rfnd_1", **fields):
        return Refund.objects.create(
            order=self.order_row,
            amount=Decimal(amount),
            tax_amount=Decimal(tax),
            reason="test",
            kind=Refund.Kind.PARTIAL,
            status=Refund.Status.PROCESSED,
            gateway_refund_id=ref,
            **fields,
        )

    def refused(self, message):
        with self.assertRaisesMessage(InvoiceUnavailable, message):
            issue_credit_notes(self.order_row)

    def download(self):
        url = reverse("v1:store:order-credit-note", args=[self.order_row.pk])
        return self.client.get(url)

    def test_owner_downloads_notes_carrying_the_stored_refund_figures(self):
        invoice = issue_invoice(self.order_row)
        self.refund("100.00", "15.25")
        self.refund("900.00", "137.29", ref="rfnd_2")
        response = self.download()
        self.assertEqual(response.status_code, 200)
        self.assertIn("credit-note-CN-", response["Content-Disposition"])
        first, second = (note.data for note in CreditNote.objects.order_by("sequence"))
        self.assertEqual(first["lines"][0]["taxable"], "84.75")
        self.assertEqual(
            [tax["amount"] for tax in first["lines"][0]["taxes"]], ["7.63", "7.62"]
        )
        self.assertIn(invoice.number, first["against"])
        self.assertEqual(
            Decimal(first["total"]) + Decimal(second["total"]),
            Decimal(invoice.data["total"]),
        )
        self.assertEqual(
            Decimal(first["tax_total"]) + Decimal(second["tax_total"]),
            Decimal(invoice.data["tax_total"]),
        )
        self.assertEqual(self.download().status_code, 200)
        self.assertEqual(CreditNote.objects.count(), 2)

    def test_a_replaced_refund_row_keeps_its_note(self):
        row = self.refund("100.00", "15.25")
        (note,) = issue_credit_notes(self.order_row)
        row.delete()
        self.refund("100.00", "15.25")
        self.assertEqual(issue_credit_notes(self.order_row), [note])

    def test_a_returned_item_is_credited_on_its_own_line(self):
        item = self.order_row.items.get()
        request = ReturnRequest.objects.create(
            order=self.order_row, reason_code="damaged"
        )
        ReturnRequestLine.objects.create(
            return_request=request, order_item=item, quantity_returned=1
        )
        self.refund("100.00", "15.25", idempotency_key=f"return-request-{request.pk}")
        (note,) = issue_credit_notes(self.order_row)
        self.assertEqual(note.data["lines"][0]["quantity"], "1")

    def test_what_cannot_be_credited_is_refused(self):
        self.refused("no refund has been processed")
        row = self.refund("100.00", "15.25", ref=None)
        self.refused("provider reference")
        Refund.objects.filter(pk=row.pk).update(
            gateway_refund_id="rfnd_1", amount=Decimal("1000.01")
        )
        self.refused("more than the invoice")
        self.assertEqual(CreditNote.objects.count(), 0)

    def test_a_sale_refunded_before_any_download_still_gets_its_note(self):
        self.refund("1000.00", "152.54")
        self.order_row.payment_status = "refunded"
        self.order_row.save(update_fields=["payment_status"])
        (note,) = issue_credit_notes(self.order_row)
        self.assertEqual(note.data["total"], note.invoice.data["total"])
        with self.assertRaisesMessage(InvoiceUnavailable, "refunded"):
            issue_invoice(self.order_row)

    def test_a_completing_return_credits_the_shipping_line_too(self):
        invoice = issue_invoice(self.order_row)
        shipping = {**invoice.data["lines"][0], "description": "Shipping"}
        shipping.update(amount="100.00", taxable="84.75")
        shipping["taxes"] = [
            {**tax, "amount": amount}
            for tax, amount in zip(shipping["taxes"], ("7.63", "7.62"), strict=True)
        ]
        invoice.data["lines"].append(shipping)
        invoice.data.update(total="1100.00", tax_total="167.79")
        invoice.save(update_fields=["data"])
        self.refund("500.00", "76.27")
        request = ReturnRequest.objects.create(
            order=self.order_row, reason_code="damaged"
        )
        ReturnRequestLine.objects.create(
            return_request=request,
            order_item=self.order_row.items.get(),
            quantity_returned=1,
        )
        self.refund(
            "600.00",
            "91.52",
            ref="rfnd_2",
            idempotency_key=f"return-request-{request.pk}",
        )
        notes = issue_credit_notes(self.order_row)
        self.assertEqual(
            [line["amount"] for line in notes[1].data["lines"]], ["545.45", "54.55"]
        )
        for position, line in enumerate(invoice.data["lines"]):
            for field in ("amount", "taxable"):
                credited = sum(
                    Decimal(row[field])
                    for note in notes
                    for row in note.data["lines"]
                    if row["line"] == position
                )
                self.assertEqual(credited, Decimal(line[field]))

    def test_a_request_approved_first_keeps_its_items(self):
        item = self.order_row.items.get()
        later, first = (
            RefundRequest.objects.create(
                order=self.order_row,
                requester=self.buyer,
                reason="r",
                items=[item.pk],
                status=RefundRequestStatus.APPROVED,
                decided_at=timezone.now() + timedelta(minutes=minutes),
            )
            for minutes in (5, 1)
        )
        self.assertIn(0, _named_lines(self.order_row, f"refund-request-{first.pk}"))
        self.assertEqual(_named_lines(self.order_row, f"refund-request-{later.pk}"), {})

    def test_another_user_gets_a_404(self):
        self.refund("100.00", "15.25")
        self.make_user("other")
        self.api_login("other")
        self.assertEqual(self.download().status_code, 404)

    def test_staff_download_from_the_order_page(self):
        self.client.force_login(
            User.objects.create_superuser("boss", "b@example.com", "S3cure-Pass!")
        )
        change = reverse("admin:orders_order_change", args=[self.order_row.pk])
        url = reverse("admin:orders_order_credit_note", args=[self.order_row.pk])
        self.assertNotContains(self.client.get(change), url)
        self.refund("100.00", "15.25")
        self.assertContains(self.client.get(change), url)
        self.assertEqual(self.client.get(url)["Content-Type"], "application/pdf")

    def test_allocation_adds_back_to_the_total(self):
        parts = _allocate(Decimal("0.05"), [Decimal(1)] * 3)
        self.assertEqual(sum(parts), Decimal("0.05"))
        self.assertEqual(max(parts) - min(parts), Decimal("0.01"))
