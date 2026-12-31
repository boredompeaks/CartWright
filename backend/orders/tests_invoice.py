"""GST invoices: printed values are the stored ones, numbering is consecutive."""

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.db.models import Q
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from ops.models import InvoiceSettings, SiteSettings
from orders import documents
from orders import invoices as invoices_module
from orders.invoice_pdf import _MAX_CHARS, _MAX_LINES, _lines
from orders.invoices import InvoiceUnavailable, issue_invoice
from orders.models import DocumentRefusal, Invoice, Order
from tax.models import TaxRate

from .tests_tax import TAX_ON, TaxTestCase


@TAX_ON
class InvoiceTests(TaxTestCase):
    def setUp(self):
        super().setUp()
        self.make_policy()
        self.settings_row = InvoiceSettings.objects.create(
            name="Sample Traders",
            address="1 Example Road, Bengaluru 560001",
            gstin="29ABCDE1234F1Z5",
        )

    def confirmed_order(self, status="shipped", **changes):
        order = self.order()
        changes = {"status": "confirmed", "payment_status": "captured", **changes}
        for field, value in changes.items():
            setattr(order, field, value)
        order.save(update_fields=list(changes))
        if status != "confirmed":
            order.status = status
            order.save(update_fields=["status"])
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
        with self.assertRaises(InvoiceUnavailable):
            issue_invoice(self.order(), early=True)
        self.seed_session_cart([(self.product, 1)])
        self.assertEqual(self.download(self.order()).status_code, 409)
        self.assertEqual(Invoice.objects.count(), 0)

    def test_missing_seller_details_are_refused(self):
        order = self.confirmed_order()
        InvoiceSettings.objects.update(gstin="")
        self.assert_refused(order, "Invoice settings")

    def test_blank_fields_print_the_site_settings(self):
        InvoiceSettings.objects.update(name="", footer_note="Thank you")
        SiteSettings.objects.update_or_create(
            pk=1,
            defaults={
                "name": "Store Name",
                "support_phone": "080 1234",
                "support_email": "help@example.com",
            },
        )
        seller = issue_invoice(self.confirmed_order()).data["seller"]
        self.assertEqual(
            (seller["name"], seller["phone"], seller["email"], seller["footer"]),
            ("Store Name", "080 1234", "help@example.com", "Thank you"),
        )

    def test_the_sweep_invoices_dispatched_orders_and_dates_them_then(self):
        order = self.confirmed_order()
        march = datetime(2026, 3, 30, 12, tzinfo=UTC)
        Order.objects.filter(pk=order.pk).update(shipped_at=march)
        InvoiceSettings.objects.update(issue_from=march.date())
        self.seed_session_cart([(self.product, 1)])
        self.confirmed_order(status="confirmed")
        call_command("issue_gst_documents", verbosity=0)
        invoice = Invoice.objects.get()
        self.assertEqual(
            (invoice.order_id, invoice.issued_on.isoformat(), invoice.financial_year),
            (order.pk, "2026-03-30", "25-26"),
        )

    def test_orders_dispatched_before_invoicing_started_are_left_alone(self):
        order = self.confirmed_order()
        Order.objects.filter(pk=order.pk).update(
            shipped_at=datetime(2020, 1, 1, tzinfo=UTC)
        )
        call_command("issue_gst_documents", verbosity=0)
        order.refresh_from_db()
        self.assert_refused(order, "before invoicing started")

    def test_only_staff_can_invoice_before_dispatch(self):
        order = self.confirmed_order(status="confirmed")
        self.assert_refused(order, "when the order ships")
        self.assertEqual(issue_invoice(order, early=True).sequence, 1)
        self.assertEqual(self.download(order).status_code, 200)

    def test_the_invoice_stays_available_after_the_money_goes_back(self):
        order = self.confirmed_order()
        number = issue_invoice(order).number
        for status in ("refunded", "cod_refused"):
            order.payment_status = status
            with self.subTest(status):
                self.assertEqual(issue_invoice(order).number, number)

    def test_untaxed_order_is_refused(self):
        with override_settings(TAX_POLICY_ENABLED=False):
            order = self.confirmed_order()
        self.assert_refused(order, "no GST record")

    def test_indian_scripts_and_the_rupee_sign_print(self):
        order = self.confirmed_order(
            full_name="आशा शर्मा", address="₹ தமிழ் বাংলা ಕನ್ನಡ ગુજરાતી ਪੰਜਾਬੀ"
        )
        self.assertEqual(self.download(order).status_code, 200)

    def test_text_no_bundled_font_can_print_is_refused(self):
        order = self.confirmed_order(full_name="Sam \U0001f600")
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
        order = self.confirmed_order(status="confirmed", payment_status="pending")
        with self.assertRaisesMessage(InvoiceUnavailable, "when the order ships"):
            issue_invoice(order, early=True)

    def test_exempt_supply_is_a_bill_of_supply(self):
        TaxRate.objects.all().update(exempt=True)
        data = issue_invoice(self.confirmed_order()).data
        self.assertEqual(data["title"], "Bill of Supply")
        self.assertEqual(data["lines"][0]["taxes"][0]["rate"], "exempt")
        self.assertEqual(data["lines"][0]["amount"], data["total"])

    def test_staff_download_from_the_order_and_edit_the_settings(self):
        order = self.confirmed_order()
        boss = User.objects.create_superuser("boss", "b@example.com", "S3cure-Pass!")
        self.client.force_login(boss)
        url = reverse("admin:orders_order_invoice", args=[order.pk])
        change = reverse("admin:orders_order_change", args=[order.pk])
        self.assertContains(self.client.get(change), f'formaction="{url}"')
        InvoiceSettings.objects.update(name="", gstin="")
        SiteSettings.objects.update_or_create(pk=1, defaults={"name": "Store Name"})
        self.assertRedirects(
            self.client.post(url), change, fetch_redirect_response=False
        )
        InvoiceSettings.objects.update(gstin="29ABCDE1234F1Z5")
        self.assertEqual(self.client.post(url)["Content-Type"], "application/pdf")
        self.assertEqual(self.client.get(url)["Content-Type"], "application/pdf")
        self.assertContains(self.client.get(change), f'href="{url}"')

    def staff(self, role):
        user = User.objects.create_user(role, password="S3cure-Pass!", is_staff=True)
        user.groups.add(Group.objects.get_or_create(name=role)[0])
        self.client.force_login(user)

    def test_only_a_post_by_a_fulfiller_mints_an_invoice(self):
        order = self.confirmed_order(status="confirmed")
        url = reverse("admin:orders_order_invoice", args=[order.pk])
        change = reverse("admin:orders_order_change", args=[order.pk])
        self.staff("finance")
        self.assertRedirects(
            self.client.get(url), change, fetch_redirect_response=False
        )
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertEqual(Invoice.objects.count(), 0)
        self.staff("inventory")
        self.assertEqual(self.client.post(url)["Content-Type"], "application/pdf")
        self.assertEqual(Invoice.objects.count(), 1)
        self.staff("support")
        self.assertEqual(self.client.get(url)["Content-Type"], "application/pdf")

    def test_refused_orders_do_not_starve_the_rest_and_are_retried(self):
        self.product.variants.update(stock=100)
        stuck = []
        for _ in range(3):
            self.seed_session_cart([(self.product, 1)])
            stuck.append(self.confirmed_order(full_name="Sam \U0001f600"))
        self.seed_session_cart([(self.product, 1)])
        good = self.confirmed_order()
        with mock.patch.object(documents, "_BATCH", 2):
            documents.issue_due_documents()
            documents.issue_due_documents()
            self.assertTrue(Invoice.objects.filter(order=good).exists())
            rows = DocumentRefusal.objects.all()
            self.assertEqual({row.order_id for row in rows}, {o.pk for o in stuck})
            self.assertIn("cannot print", rows[0].reason)
            Order.objects.filter(pk__in=[o.pk for o in stuck]).update(full_name="Sam")
            documents.issue_due_documents()
            documents.issue_due_documents()
        self.assertEqual(Invoice.objects.count(), 4)
        self.assertFalse(DocumentRefusal.objects.exists())

    def test_one_orders_crash_does_not_stop_the_sweep(self):
        first = self.confirmed_order()
        self.seed_session_cart([(self.product, 1)])
        second = self.confirmed_order()
        real = documents.issue_invoice

        def crash_on_first(order):
            if order.pk == first.pk:
                raise ValueError("boom")
            return real(order)

        with mock.patch.object(documents, "issue_invoice", crash_on_first):
            with self.assertLogs("orders.documents", "ERROR"):
                self.assertEqual(documents.issue_due_documents(), 1)
        self.assertTrue(Invoice.objects.filter(order=second).exists())
        self.assertEqual(DocumentRefusal.objects.get().order_id, first.pk)

    def test_a_long_address_is_bounded_and_a_normal_one_is_whole(self):
        normal = "Flat 4\nB Wing\nMG Road"
        self.assertEqual(_lines(normal), normal.split("\n"))
        many = "x\n" * 20000
        self.assertEqual(len(_lines(many)), _MAX_LINES)
        self.assertLessEqual(sum(map(len, _lines(many))), _MAX_CHARS + 10)
        self.assertLessEqual(len("".join(_lines("W" * 20000))), _MAX_CHARS + 10)

    def test_customers_are_not_told_how_to_configure_the_store(self):
        order = self.confirmed_order()
        InvoiceSettings.objects.update(gstin="")
        response = self.download(order)
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("Invoice settings", response.json()["error"])

    def test_dates_and_the_financial_year_follow_indian_time(self):
        order = self.confirmed_order()
        # 00:30 on 1 April in India, still 31 March in UTC.
        moment = datetime(2026, 3, 31, 19, tzinfo=UTC)
        Order.objects.filter(pk=order.pk).update(shipped_at=moment)
        InvoiceSettings.objects.update(issue_from=date(2026, 4, 1))
        self.assertEqual(documents.issue_due_documents(), 1)
        invoice = Invoice.objects.get()
        self.assertEqual(
            (invoice.issued_on, invoice.financial_year), (date(2026, 4, 1), "26-27")
        )

    def test_invoicing_starts_on_the_indian_date(self):
        InvoiceSettings.objects.update(issue_from=None)
        now = datetime(2026, 3, 31, 19, tzinfo=UTC)
        with mock.patch.object(timezone, "now", return_value=now):
            row = InvoiceSettings.load()
            row.save()
        self.assertEqual(row.issue_from, date(2026, 4, 1))

    def test_a_customer_cannot_use_the_staff_download(self):
        order = self.confirmed_order()
        self.client.force_login(self.buyer)
        url = reverse("admin:orders_order_invoice", args=[order.pk])
        self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(Invoice.objects.count(), 0)

    def test_settings_form_prefills_without_pinning_and_shows_an_example(self):
        SiteSettings.objects.update_or_create(pk=1, defaults={"name": "Store Name"})
        InvoiceSettings.objects.update(name="")
        boss = User.objects.create_superuser("boss", "b@example.com", "S3cure-Pass!")
        self.client.force_login(boss)
        page = reverse("admin:ops_invoicesettings_change", args=[1])
        self.assertContains(self.client.get(page), 'value="Store Name"')
        form = {
            "name": "Store Name",
            "address": "1 Example Road",
            "gstin": "29ABCDE1234F1Z5",
        }
        self.assertEqual(self.client.post(page, form).status_code, 302)
        self.assertEqual(InvoiceSettings.load().name, "")
        self.client.post(page, {**form, "name": "Legal Name Pvt Ltd"})
        self.assertEqual(InvoiceSettings.load().name, "Legal Name Pvt Ltd")
        example = self.client.get(reverse("admin:ops_invoicesettings_example"))
        self.assertEqual(example["Content-Type"], "application/pdf")
        self.assertEqual(Invoice.objects.count(), 0)
