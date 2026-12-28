import logging

from django.contrib import admin, messages
from django.db import transaction
from django.utils import timezone

from common.admin import (
    CONFIRMATION_NOTE_FIELD,
    ConfirmationNoteForm,
    RoleAwareModelAdmin,
)

from .. import refunds as refunds_core
from ..models import Order, Refund, RefundRequest
from ..tax import REQUEST_KEY_PREFIX

# Amounts are derived beside the customer seam that writes items, so the two
# cannot read the list differently.
from ..views.refund import refund_request_amount

logger = logging.getLogger("orders.admin")


class RefundRequestDecisionNoteForm(ConfirmationNoteForm):
    """The note is required here only: a refund decision must explain itself."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields[CONFIRMATION_NOTE_FIELD]
        field.required = True
        field.help_text = "Required. Recorded verbatim in the admin audit trail."


@admin.register(RefundRequest)
class RefundRequestAdmin(RoleAwareModelAdmin):
    """The staff decision on a customer's refund request.

    The ask is never money. Approval turns it into money only through the shared
    refund writer; a refusal or gateway failure leaves the request pending with no
    partial state.
    """

    capability_map = {
        "view": "refunds.create",
        "add": None,
        "change": "refunds.create",
        "delete": None,
    }
    actions = ("approve_requests", "reject_requests")
    action_capabilities = {
        "approve_requests": "refunds.create",
        "reject_requests": "refunds.create",
    }
    confirmation_required_actions = frozenset(actions)
    confirmation_reason_actions = frozenset(actions)
    list_display = (
        "id",
        "order",
        "requester",
        "status",
        "item_count",
        "created_at",
    )
    list_filter = ("status", "created_at")
    search_fields = (
        "id",
        "order__id",
        "order__order_number",
        "requester__username",
    )
    readonly_fields = (
        "order",
        "requester",
        "reason",
        "items",
        "status",
        "decided_by",
        "decided_at",
        "created_at",
    )
    date_hierarchy = "created_at"

    @admin.display(description="Items")
    def item_count(self, refund_request):
        # An empty list means the whole order, so "0" would misread the ask.
        return len(refund_request.items) if refund_request.items else "All"

    def has_add_permission(self, request):
        return False  # asked for by the customer, never hand-written

    def has_delete_permission(self, request, obj=None):
        return False  # the decision trail is never erased

    def confirmation_reason_form(self, action_name, data=None):
        if action_name not in self.confirmation_reason_actions:
            return None
        return RefundRequestDecisionNoteForm(data)

    def _required_note(self, request, action_name):
        note = self.confirmation_note(request, action_name)
        if not note:
            self.message_user(
                request,
                "A decision reason/note is required to decide a refund request.",
                messages.ERROR,
            )
        return note

    @admin.action(description="Approve selected refund requests")
    def approve_requests(self, request, queryset):
        """One note covers the selection and is recorded on every refund."""
        note = self._required_note(request, "approve_requests")
        if not note:
            return
        for refund_request in queryset:
            try:
                self._approve_refund_request(request, refund_request, note)
            except refunds_core.RefundRefused as exc:
                self.message_user(
                    request,
                    f"Refund request #{refund_request.pk}: {exc.message}.",
                    messages.ERROR,
                )
            except refunds_core.RefundGatewayError:
                self.message_user(
                    request,
                    f"Refund request #{refund_request.pk}: the payment "
                    "gateway could not complete this refund.",
                    messages.ERROR,
                )

    @admin.action(description="Reject selected refund requests")
    def reject_requests(self, request, queryset):
        note = self._required_note(request, "reject_requests")
        if not note:
            return
        for refund_request in queryset:
            with transaction.atomic():
                locked = self._lock_pending(request, refund_request.pk)
                if locked is None:
                    continue
                locked.status = RefundRequest.Status.REJECTED
                locked.decided_by = request.user
                locked.decided_at = timezone.now()
                locked.save(update_fields=["status", "decided_by", "decided_at"])
                self.log_change(
                    request,
                    locked,
                    f"Rejected refund request #{locked.pk}. Note: {note}",
                )

    def _lock_pending(self, request, request_pk):
        locked = (
            RefundRequest.objects.select_for_update()
            .filter(pk=request_pk, status=RefundRequest.Status.PENDING)
            .first()
        )
        if locked is None:
            self.message_user(
                request,
                f"Refund request #{request_pk} was already decided; nothing to do.",
                messages.WARNING,
            )
        return locked

    def _approve_refund_request(self, request, refund_request, note):
        """Decide under lock, release, then refund; approve only once settled.

        No lock is held over the gateway call. The refund writer commits its
        PENDING reservation before calling out, and runs on_settled in a SAVEPOINT
        of the settlement, so a gateway failure keeps the FAILED refund row and
        the pending request, and a hook failure rolls back only the hook.
        """
        # Lock order then request, as customer filing does, to avoid deadlock.
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=refund_request.order_id)
            locked = self._lock_pending(request, refund_request.pk)
            if locked is None:
                return
            amount = refund_request_amount(order, locked.items)

        on_settled = self._approval_recorder(request, locked.pk, order.pk, note)
        # Deterministic per request: a retry after a crash, or a request
        # re-opened by hand, replays the refund instead of paying twice.
        receipt = refunds_core.issue_refund(
            request,
            order_id=order.pk,
            amount=amount,
            reason=note,
            idempotency_key=f"{REQUEST_KEY_PREFIX}{locked.pk}",
            source="admin",
            on_settled=on_settled,
        )
        # PR193-delta4: never approve on an unprocessed receipt.
        if receipt.refund.status != Refund.Status.PROCESSED:
            raise refunds_core.RefundGatewayError(
                "Refund could not be completed; operator review required."
            )
        if receipt.replayed:
            self._record_replayed_approval(on_settled, receipt, locked.pk)

    def _approval_recorder(self, request, request_pk, order_pk, note):
        """The settlement hook that flips the request to approved."""

        def on_settled(receipt):
            updated = RefundRequest.objects.filter(
                pk=request_pk, status=RefundRequest.Status.PENDING
            ).update(
                status=RefundRequest.Status.APPROVED,
                decided_by=request.user,
                decided_at=timezone.now(),
            )
            if updated != 1:
                logger.warning(
                    "refund request %s was decided concurrently while its "
                    "refund settled; leaving the decision as recorded",
                    request_pk,
                )
                return
            # [6.12.6] the request's half of the audit trail; issue_refund records
            # the money's half. The settle path and the replay path each contain a
            # failure here and log it.
            self.log_change(
                request,
                RefundRequest.objects.get(pk=request_pk),
                f"Approved refund request #{request_pk}: refund "
                f"#{receipt.refund.id} of {receipt.refund.amount} "
                f"{receipt.order.currency} issued for order #{order_pk}. "
                f"Note: {note}",
            )

        return on_settled

    def _record_replayed_approval(self, on_settled, receipt, request_pk):
        # A replay settles nothing, so the hook has not run; commit it alone.
        try:
            with transaction.atomic():
                on_settled(receipt)
        except Exception:
            logger.exception(
                "Refund request %s replayed but its approval could not be recorded.",
                request_pk,
            )
