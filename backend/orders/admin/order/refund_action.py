import uuid

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse

# Module import: issue_refund is also an action name on OrderAdmin.
from ... import refunds as refunds_core
from ...models import Refund

_GATEWAY_FAILED = "The payment gateway could not complete this refund"


class IssueRefundForm(forms.Form):
    """Blank amount means the remaining balance.

    No business rules here: the shared refund core alone decides and words a
    refusal.
    """

    action_id = forms.CharField(widget=forms.HiddenInput)

    amount = forms.DecimalField(
        required=False,
        label="Amount",
        help_text="Leave blank to refund the order's remaining balance.",
    )
    reason = forms.CharField(
        required=False,
        label="Reason",
        help_text="Required. Recorded verbatim on the refund row.",
        widget=forms.Textarea(attrs={"rows": 2}),
    )


class RefundActionMixin:
    """The single-order refund action and its input page."""

    def refund_urls(self):
        return [
            path(
                "<path:object_id>/issue-refund/",
                self.admin_site.admin_view(self.issue_refund_view),
                name="orders_order_issue_refund",
            )
        ]

    @admin.action(description="Issue a refund for the selected order")
    def issue_refund(self, request, queryset):
        """Opens the amount and reason page. One order only: a bulk refund
        invites moving money on an order nobody looked at.
        """
        pks = list(queryset.values_list("pk", flat=True))
        if len(pks) != 1:
            self.message_user(
                request,
                "Select exactly one order to refund.",
                messages.ERROR,
            )
            return None
        return HttpResponseRedirect(
            reverse(
                f"{self.admin_site.name}:orders_order_issue_refund",
                args=[pks[0]],
            )
        )

    def issue_refund_view(self, request, object_id):
        # The page is the confirmation step. refunds.create is the authority
        # here, not staff status or the change permission.
        if not self._holds_capability(request, "refunds.create"):
            raise PermissionDenied
        order = self.get_object(request, object_id)
        if order is None:
            raise Http404("Order not found")

        if request.method != "POST":
            form = IssueRefundForm(initial={"action_id": uuid.uuid4().hex})
        else:
            form = IssueRefundForm(request.POST)
            if form.is_valid():
                return self._submit_refund(request, order, form.cleaned_data)

        return TemplateResponse(
            request,
            "admin/orders/order/issue_refund.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Issue refund for order #{order.pk}",
                "order": order,
                "form": form,
                "opts": self.model._meta,
                "cancel_url": self._change_url(order),
            },
        )

    def _change_url(self, order):
        return reverse(f"{self.admin_site.name}:orders_order_change", args=[order.pk])

    def _submit_refund(self, request, order, data):
        try:
            receipt = refunds_core.issue_refund(
                request,
                order_id=order.pk,
                amount=data["amount"],
                reason=data["reason"],
                idempotency_key=f"admin-refund-{data['action_id']}",
                source="admin",
            )
        except refunds_core.RefundRefused as exc:
            return self._refund_failed(request, f"Order #{order.pk}: {exc.message}.")
        except refunds_core.RefundGatewayError:
            return self._refund_failed(request, _GATEWAY_FAILED)
        # PR193-delta4: an unprocessed refund is not issued.
        if receipt.refund.status != Refund.Status.PROCESSED:
            return self._refund_failed(request, _GATEWAY_FAILED)
        self.message_user(
            request,
            f"Refund #{receipt.refund.id} of {receipt.refund.amount} "
            f"{receipt.order.currency} issued for order #{order.pk}.",
            messages.SUCCESS,
        )
        return HttpResponseRedirect(self._change_url(order))

    def _refund_failed(self, request, message):
        self.message_user(request, message, messages.ERROR)
        return HttpResponseRedirect(request.path)
