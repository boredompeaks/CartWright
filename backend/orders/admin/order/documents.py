"""GST invoice and credit-note buttons and downloads."""

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from ...invoices import InvoiceUnavailable
from ...models import CreditNote, Invoice, Refund


class GstDocumentsMixin:
    """The change form's GST documents."""

    @admin.display(description="Invoice")
    def gst_invoice(self, obj):
        if obj.pk is None:
            return "—"
        notes = CreditNote.objects.filter(invoice__order=obj)
        documents = [
            ("invoice", "GST invoice", Invoice.objects.filter(order=obj).exists())
        ]
        if notes.exists():
            documents.append(("credit_note", "credit notes", True))
        elif obj.refunds.filter(status=Refund.Status.PROCESSED).exists():
            documents.append(("credit_note", "credit notes", False))
        buttons = []
        for name, label, issued in documents:
            url = reverse(f"admin:orders_order_{name}", args=[obj.pk])
            # The button submits the change form, which carries the CSRF token.
            template = (
                '<a class="button" href="{}">Download {}</a>'
                if issued
                else '<button type="submit" class="button" formmethod="post"'
                ' formaction="{}" formnovalidate>Issue {}</button>'
            )
            buttons.append((format_html(template, url, label),))
        return format_html_join(" ", "{}", buttons)

    def gst_document_view(self, request, object_id, download):
        """POST issues what is due; GET only downloads what already exists."""
        issuing = request.method == "POST"
        if not (
            self.has_change_permission(request)
            or (not issuing and self.has_view_permission(request))
        ):
            raise PermissionDenied
        order = self.get_object(request, object_id)
        if order is None:
            raise Http404
        try:
            return download(order, issue=issuing, early=True)
        except InvoiceUnavailable as exc:
            self.message_user(request, f"No document: {exc.message}.", messages.ERROR)
            return HttpResponseRedirect(
                reverse("admin:orders_order_change", args=[order.pk])
            )
