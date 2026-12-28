from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseRedirect
from django.urls import path, reverse
from django.utils.html import format_html_join

from ...invoices import InvoiceUnavailable
from ...models import CreditNote, Refund
from ...views.invoice import credit_note_download, invoice_download


class GstDocumentsMixin:
    """Staff download links for GST invoices and credit notes."""

    def document_urls(self):
        return [
            path(
                f"<path:object_id>/{slug}/",
                self.admin_site.admin_view(self.gst_document_view),
                {"download": download},
                name="orders_order_" + slug.replace("-", "_"),
            )
            for slug, download in (
                ("invoice", invoice_download),
                ("credit-note", credit_note_download),
            )
        ]

    @admin.display(description="Invoice")
    def gst_invoice(self, obj):
        if obj.pk is None:
            return "—"
        links = [("Download GST invoice", "invoice")]
        if (
            CreditNote.objects.filter(invoice__order=obj).exists()
            or obj.refunds.filter(status=Refund.Status.PROCESSED).exists()
        ):
            links.append(("Download credit notes", "credit_note"))
        return format_html_join(
            " ",
            '<a class="button" href="{}">{}</a>',
            (
                (reverse(f"admin:orders_order_{name}", args=[obj.pk]), label)
                for label, name in links
            ),
        )

    def gst_document_view(self, request, object_id, download):
        if not self.has_view_permission(request):
            raise PermissionDenied
        order = self.get_object(request, object_id)
        if order is None:
            raise Http404
        try:
            return download(order, early=True)
        except InvoiceUnavailable as exc:
            self.message_user(request, f"No document: {exc.message}.", messages.ERROR)
            return HttpResponseRedirect(
                reverse("admin:orders_order_change", args=[order.pk])
            )
