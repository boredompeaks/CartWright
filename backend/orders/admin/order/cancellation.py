"""The confirmed bulk cancel of unpaid orders."""

from decimal import Decimal

from django.conf import settings
from django.contrib import admin, messages
from django.db import transaction
from django.utils import timezone

from common.money import quantize_money

# The admin cancel writers release the checkout's stock holds with the same
# vocabulary the API twin uses.
from products.models import StockReservation

from ...events import notify_transition
from ...state import (
    CAPTURED_MONEY_PAYMENT_STATUSES,
    COD_COLLECTED_ADVICE,
    TRIGGER_ADMIN_BULK_ACTION,
    fulfilment_for_status,
)
from .transitions import LockedOrdersMixin, _append_status_event


class CancellationMixin(LockedOrdersMixin):
    """Cancel selected and its confirmation page."""

    def confirmation_details(self, request, action_name, objects):
        """What cancelling this selection actually costs, before it happens.

        The amount and currency, the lines affected and the state each row ends
        in; rows the action will NOT touch are spelled out too, because "3
        orders, only 1 cancelled" is the surprise this payload prevents.
        """
        if action_name != "cancel_pending":
            return {}
        orders = list(objects)
        # task: T-20261210-006 — a pending order holding captured money is
        # not cancelable as unpaid, so the confirmation must not promise
        # its cancellation.
        cancelable = [
            order
            for order in orders
            if order.status == "pending"
            and order.payment_status not in CAPTURED_MONEY_PAYMENT_STATUSES
            and order.payment_status != "cod_collected"
            and not order.has_queued_capture()
        ]
        # Money stays Decimal end to end and is quantized before rendering;
        # currencies are listed rather than assumed (the denomination is a
        # setting, not a constant).
        total = quantize_money(
            sum((order.total_amount for order in cancelable), Decimal("0")),
            settings.DEFAULT_CURRENCY,
        )
        currencies = sorted({order.currency for order in orders})
        return {
            "summary": (
                f"{len(cancelable)} of {len(orders)} selected order(s) will be "
                f"cancelled, totalling {total} {'/'.join(currencies)}"
            ),
            "rows": [self._cancel_confirmation_row(order) for order in orders],
        }

    def _cancel_confirmation_row(self, order):
        # task: T-20261210-006 — a pending row holding captured money is
        # skipped like a paid row, with its own reason naming the refund.
        held = (
            order.status == "pending"
            and order.payment_status in CAPTURED_MONEY_PAYMENT_STATUSES
        )
        # #166: a queued capture is skipped like a held one, with its own reason.
        queued = order.status == "pending" and not held and order.has_queued_capture()
        collected = order.payment_status == "cod_collected"
        pending = (
            order.status == "pending" and not held and not queued and not collected
        )
        # A row is skipped because it is NOT pending, and only one of those
        # reasons is "it is paid": an already-cancelled order must not be told
        # it was paid.
        unchanged_reason = (
            "(already cancelled)"
            if order.status == "cancelled"
            else "(cash collected, never cancelled here)"
            if collected
            else (
                "(captured payment held — refund it, never cancelled here)"
                if held
                else (
                    "(captured payment queued — wait for it to settle, "
                    "never cancelled here)"
                    if queued
                    else "(paid, never cancelled here)"
                )
            )
        )
        return {
            "label": str(order),
            "fields": [
                ("Amount", order.total_amount),
                ("Currency", order.currency),
                (
                    "Resulting state",
                    f"{order.status} → cancelled"
                    if pending
                    else f"{order.status} → unchanged {unchanged_reason}",
                ),
            ],
            "items": [str(item) for item in order.items.all()],
        }

    def _cancel_change_message(self, request):
        """The audit change message for a cancelled selection.

        The operator's optional reason from the interstitial is merged in so the
        trail carries WHY; with no reason typed the message is the original one.
        """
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
        count = 0
        queued_skipped = 0
        cancelled_pks = []
        if unpaid_pks:
            with transaction.atomic():
                # Per-row saves in one atomic block, each status re-checked
                # under the row lock: a row that flipped pending->confirmed is a
                # PAID order now, and cancelling paid orders is impossible by
                # design, so it is skipped, never swept.
                for order in self._locked_orders(queryset, unpaid_pks):
                    if order.status != "pending":
                        continue
                    # task: T-20261210-006 — pending-plus-captured holds
                    # real money, so it is skipped here under the lock
                    # (the skipped message routes it to the refund seam)
                    # rather than cancelled as unpaid.
                    if order.payment_status in CAPTURED_MONEY_PAYMENT_STATUSES:
                        continue
                    # #166: a queued capture is charged money not yet applied;
                    # skip it loudly (counted below), never cancel it.
                    if order.has_queued_capture():
                        queued_skipped += 1
                        continue
                    if order.payment_status == "cod_collected":
                        continue
                    _append_status_event(
                        order,
                        from_status=order.status,
                        to_status="cancelled",
                        actor=request.user,
                        trigger=TRIGGER_ADMIN_BULK_ACTION,
                    )
                    previous_status = order.status
                    order.status = "cancelled"
                    # The stamp rides the same save; a pending order's
                    # cancelled_at is NULL, so the is-none guard never
                    # overwrites one and a re-run skips already-cancelled rows.
                    order.cancelled_at = order.cancelled_at or timezone.now()
                    # A cancelled order was never fulfilled.
                    order.fulfilment_status = fulfilment_for_status("cancelled")
                    # updated_at rides update_fields explicitly (see
                    # _bulk_set_status).
                    order.save(
                        update_fields=[
                            "status",
                            "cancelled_at",
                            "fulfilment_status",
                            "updated_at",
                        ]
                    )
                    # A cancelled checkout releases its holds in this same
                    # transaction, exactly like the API twin; the active-only
                    # filter is a no-op on already-released holds.
                    order.stock_reservations.filter(
                        status=StockReservation.Status.ACTIVE
                    ).update(status=StockReservation.Status.RELEASED)
                    # The side-effect hook rides the same atomic block; skipped
                    # rows never reach it.
                    notify_transition(order, previous_status, "cancelled")
                    count += 1
                    cancelled_pks.append(order.pk)
        skipped = queryset.count() - count
        # Any status: a shipped or delivered row is not "refund it" either.
        collected_skipped = (
            queryset.filter(payment_status="cod_collected")
            .exclude(status="cancelled")
            .count()
        )
        if count:
            # Only rows actually cancelled get a history entry; skipped rows
            # (held/queued captures, status flips) must not read as cancelled.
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
        if collected_skipped:
            self.message_user(
                request,
                f"{collected_skipped} order(s) skipped — their cash on delivery "
                f"is already recorded. {COD_COLLECTED_ADVICE}",
                messages.WARNING,
            )
        refund_skipped = skipped - queued_skipped - collected_skipped
        if refund_skipped:
            self.message_user(
                request,
                f"{refund_skipped} order(s) skipped — paid orders cannot be "
                f"cancelled (refund them via "
                f"POST /api/v1/admin/orders/<id>/refund/).",
                messages.WARNING,
            )
