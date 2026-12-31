"""The refund action and its input page."""

import uuid

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse

# The ONE issuance core, bound as a module because ``issue_refund`` is also the
# action's name on OrderAdmin; the API seam and this admin action call the same
# locks, balance gate and gateway call.
from ... import refunds as refunds_core
from ..refund_wording import refund_progress


class IssueRefundForm(forms.Form):
    """The operator's input on the refund interstitial.

    Neither field carries a business rule: blank ``amount`` means the remaining
    balance, and ``reason`` is passed through so the shared core is the ONE
    authority on whether a refund may be issued and what a refusal says.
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
    """Refund one selected order."""

    @admin.action(description="Issue a refund for the selected order")
    def issue_refund(self, request, queryset):
        """Route the selection to the amount/reason page.

        One order at a time on purpose: a bulk entry point would invite a slip
        of the selection to move money on an order nobody looked at.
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
        """The intermediate page: collect the amount and reason, then issue.

        ``refunds.create`` is the authority here, not the model's change
        capability; issuance is the shared core the API seam calls, so a
        refusal leaves the order exactly as it was.
        """
        if not self._holds_capability(request, "refunds.create"):
            raise PermissionDenied
        order = self.get_object(request, object_id)
        if order is None:
            raise Http404("Order not found")

        if request.method == "POST":
            form = IssueRefundForm(request.POST)
            if form.is_valid():
                try:
                    receipt = refunds_core.issue_refund(
                        request,
                        order_id=order.pk,
                        amount=form.cleaned_data["amount"],
                        reason=form.cleaned_data["reason"],
                        idempotency_key=(
                            f"admin-refund-{form.cleaned_data['action_id']}"
                        ),
                        source="admin",
                    )
                except refunds_core.RefundRefused as exc:
                    self.message_user(
                        request,
                        f"Order #{order.pk}: {exc.message}.",
                        messages.ERROR,
                    )
                    return HttpResponseRedirect(request.path)
                except refunds_core.RefundGatewayError:
                    self.message_user(
                        request,
                        "The payment gateway could not complete this refund",
                        messages.ERROR,
                    )
                    return HttpResponseRedirect(request.path)
                if not receipt.refund.accepted_by_gateway:
                    # task: PR193-delta4 -- an unaccepted refund is not issued.
                    self.message_user(
                        request,
                        "The payment gateway could not complete this refund",
                        messages.ERROR,
                    )
                    return HttpResponseRedirect(request.path)
                self.message_user(
                    request,
                    f"Refund #{receipt.refund.id} of {receipt.refund.amount} "
                    f"{receipt.order.currency} "
                    f"{refund_progress(receipt.refund)} for order #{order.pk}.",
                    messages.SUCCESS,
                )
                return HttpResponseRedirect(
                    reverse(
                        f"{self.admin_site.name}:orders_order_change",
                        args=[order.pk],
                    )
                )
        else:
            form = IssueRefundForm(initial={"action_id": uuid.uuid4().hex})

        return TemplateResponse(
            request,
            "admin/orders/order/issue_refund.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Issue refund for order #{order.pk}",
                "order": order,
                "form": form,
                "opts": self.model._meta,
                "cancel_url": reverse(
                    f"{self.admin_site.name}:orders_order_change",
                    args=[order.pk],
                ),
            },
        )
