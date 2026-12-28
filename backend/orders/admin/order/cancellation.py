from decimal import Decimal

from django.conf import settings
from django.contrib import admin, messages
from django.db import transaction

from common.money import quantize_money

from .transitions import (
    CAPTURE_HELD,
    CAPTURE_QUEUED,
    NOT_PENDING,
    apply_bulk_status,
    cancel_blocker,
)

_UNCHANGED_REASONS = {
    NOT_PENDING: "(paid, never cancelled here)",
    CAPTURE_HELD: "(captured payment held — refund it, never cancelled here)",
    CAPTURE_QUEUED: (
        "(captured payment queued — wait for it to settle, never cancelled here)"
    ),
}


def _confirmation_row(order, blocker):
    # Only a non-pending order may be "paid", and a cancelled one is not.
    if blocker is None:
        outcome = "cancelled"
    elif order.status == "cancelled":
        outcome = "unchanged (already cancelled)"
    else:
        outcome = f"unchanged {_UNCHANGED_REASONS[blocker]}"
    return {
        "label": str(order),
        "fields": [
            ("Amount", order.total_amount),
            ("Currency", order.currency),
            ("Resulting state", f"{order.status} → {outcome}"),
        ],
        "items": [str(item) for item in order.items.all()],
    }


class CancellationMixin:
    """The unpaid-only cancel action and its confirmation page."""

    def confirmation_details(self, request, action_name, objects):
        """What the selection would cancel, and why the rest stays."""
        if action_name != "cancel_pending":
            return {}
        orders = [(order, cancel_blocker(order)) for order in objects]
        cancelable = [order for order, blocker in orders if blocker is None]
        # Money stays Decimal; the currency is a setting, so list what is there.
        total = quantize_money(
            sum((order.total_amount for order in cancelable), Decimal("0")),
            settings.DEFAULT_CURRENCY,
        )
        currencies = sorted({order.currency for order, _ in orders})
        return {
            "summary": (
                f"{len(cancelable)} of {len(orders)} selected order(s) will be "
                f"cancelled, totalling {total} {'/'.join(currencies)}"
            ),
            "rows": [_confirmation_row(order, blocker) for order, blocker in orders],
        }

    def _cancel_change_message(self, request):
        message = "Bulk action: order cancelled."
        note = self.confirmation_note(request, "cancel_pending")
        if note:
            message = f"{message} Reason: {note}"
        return message

    @admin.action(description="Cancel selected (unpaid only)")
    def cancel_pending(self, request, queryset):
        unpaid_pks = list(
            queryset.filter(status="pending").values_list("pk", flat=True)
        )
        cancelled_pks = []
        queued_skipped = 0
        if unpaid_pks:
            with transaction.atomic():
                # Re-check under the row lock: a row that flipped to confirmed is
                # paid now. T-20261210-006: captured money on a pending order goes
                # through the refund seam. #166: so does a queued capture.
                for order in self._locked_orders(queryset, unpaid_pks):
                    blocker = cancel_blocker(order)
                    if blocker == CAPTURE_QUEUED:
                        queued_skipped += 1
                    if blocker is not None:
                        continue
                    apply_bulk_status(order, "cancelled", actor=request.user)
                    cancelled_pks.append(order.pk)
        self._report_cancellation(request, queryset, cancelled_pks, queued_skipped)

    def _report_cancellation(self, request, queryset, cancelled_pks, queued_skipped):
        count = len(cancelled_pks)
        paid_skipped = queryset.count() - count - queued_skipped
        # Only rows actually cancelled get a history entry.
        if count:
            self.log_bulk_action(
                request,
                self.get_queryset(request).filter(pk__in=cancelled_pks),
                self._cancel_change_message(request),
            )
            self.message_user(
                request, f"{count} unpaid order(s) cancelled.", messages.SUCCESS
            )
        if queued_skipped:
            self.message_user(
                request,
                f"{queued_skipped} order(s) skipped — a captured payment is "
                f"queued against them and has not been applied yet; wait for "
                f"it to settle before cancelling.",
                messages.WARNING,
            )
        if paid_skipped:
            self.message_user(
                request,
                f"{paid_skipped} order(s) skipped — paid orders cannot be "
                f"cancelled (refund them via "
                f"POST /api/v1/admin/orders/<id>/refund/).",
                messages.WARNING,
            )
