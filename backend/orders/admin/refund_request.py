"""The staff decision over customer refund requests."""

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
from ..models import Order, RefundRequest

# The amount a request asks for is derived beside the customer seam that writes
# ``items``, so the staff decision cannot read the list by a drifting second
# rule.
from ..tax import REQUEST_KEY_PREFIX
from ..views.refund import refund_request_amount
from .refund_wording import refund_progress

logger = logging.getLogger(__name__)


class RefundRequestDecisionNoteForm(ConfirmationNoteForm):
    """The decision note is REQUIRED on the refund-request surface.

    The shared interstitial treats a note as optional, but a refund decision is
    a financial act that has to explain itself later, so this surface tightens
    only its own field; the base stays optional for every other action.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields[CONFIRMATION_NOTE_FIELD]
        field.required = True
        field.help_text = "Required. Recorded verbatim in the admin audit trail."


@admin.register(RefundRequest)
class RefundRequestAdmin(RoleAwareModelAdmin):
    """The staff decision over a customer's refund request.

    The ask is never money: approval turns it into money only by calling the
    shared refund writer, and it locks the order and the request, derives the
    amount, issues the refund and only then marks the request approved - so a
    refusal or gateway failure leaves it pending with no partial state.
    ``refunds.create`` gates view and change; no role gets add or delete, every
    field is read-only, and the only writes are the confirmation-gated actions.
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
        # An empty list is the whole order, so "0" would misread the ask.
        return len(refund_request.items) if refund_request.items else "All"

    def has_add_permission(self, request):
        return False  # asked for by the customer, never hand-written

    def has_delete_permission(self, request, obj=None):
        return False  # the decision trail is never erased

    def confirmation_reason_form(self, action_name, data=None):
        if action_name not in self.confirmation_reason_actions:
            return None
        return RefundRequestDecisionNoteForm(data)

    @admin.action(description="Approve selected refund requests")
    def approve_requests(self, request, queryset):
        """Turn pending requests into refunds through the ONE money writer.

        One note covers the selection - it is recorded as the reason on every
        refund issued. A request no longer pending is skipped, and the
        idempotency key makes a second approval collapse onto the refund it
        already produced.
        """
        note = self.confirmation_note(request, "approve_requests")
        if not note:
            self.message_user(
                request,
                "A decision reason/note is required to decide a refund request.",
                messages.ERROR,
            )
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
        """Decline pending requests without touching money or the order."""
        note = self.confirmation_note(request, "reject_requests")
        if not note:
            self.message_user(
                request,
                "A decision reason/note is required to decide a refund request.",
                messages.ERROR,
            )
            return

        for refund_request in queryset:
            with transaction.atomic():
                locked = (
                    RefundRequest.objects.select_for_update()
                    .filter(
                        pk=refund_request.pk,
                        status=RefundRequest.Status.PENDING,
                    )
                    .first()
                )
                if locked is None:
                    self._already_decided(request, refund_request.pk)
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

    def _approve_refund_request(self, request, refund_request, note):
        """One approval: lock, reserve/settle, then flip the request.

        The lock order is order-then-request, the same order the customer
        filing seam takes, so a decision and a concurrent filing serialize
        instead of deadlocking.

        Phase A holds those locks only long enough to decide the request is
        still pending and derive its amount; every lock is released before
        the gateway is called. Phase B calls the one refund writer, whose
        PENDING reservation is committed before its gateway call and whose
        settlement is a short transaction of its own. The request is flipped
        to APPROVED by ``on_settled`` INSIDE that settlement transaction
        under its own SAVEPOINT, so a gateway failure leaves the request
        PENDING beside a committed FAILED Refund row rather than erasing
        either, and a hook failure rolls back only the hook. A request
        decided concurrently while the gateway was out is logged and left
        alone.
        """
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=refund_request.order_id)
            locked = (
                RefundRequest.objects.select_for_update()
                .filter(
                    pk=refund_request.pk,
                    status=RefundRequest.Status.PENDING,
                )
                .first()
            )
            if locked is None:
                self._already_decided(request, refund_request.pk)
                return

            amount = refund_request_amount(order, locked.items)
            request_pk = locked.pk
            order_pk = order.pk

        def on_settled(receipt):
            updated = RefundRequest.objects.filter(
                pk=request_pk,
                status=RefundRequest.Status.PENDING,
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
            decided = RefundRequest.objects.get(pk=request_pk)
            # [6.12.6] The request's own half of the privileged-action
            # trail; issue_refund records the money's half against the
            # Refund row. The hook never raises to its caller: the settle
            # path contains it in a SAVEPOINT (settlement.run_on_settled) and
            # the replay path in its own transaction below, both logging a
            # failure. A log_change failure is therefore contained without
            # swallowing it inside an already-aborted transaction.
            self.log_change(
                request,
                decided,
                f"Approved refund request #{request_pk}: refund "
                f"#{receipt.refund.id} of {receipt.refund.amount} "
                f"{receipt.order.currency} {refund_progress(receipt.refund)} "
                f"for order #{order_pk}. Note: {note}",
            )

        # Deterministic per request, so a retry after a crash - or a request
        # an operator re-opened by hand - collapses onto the refund it
        # already produced instead of paying twice.
        receipt = refunds_core.issue_refund(
            request,
            order_id=order_pk,
            amount=amount,
            reason=note,
            idempotency_key=f"{REQUEST_KEY_PREFIX}{request_pk}",
            key_is_identity=True,
            source="admin",
            on_settled=on_settled,
        )
        if not receipt.refund.accepted_by_gateway:
            # task: PR193-delta4 -- never approve on an unpaid receipt.
            raise refunds_core.RefundGatewayError(
                "Refund could not be completed; operator review required."
            )
        if receipt.refund.awaits_gateway:
            self.message_user(
                request,
                f"Refund request #{request_pk}: the refund is "
                f"{refund_progress(receipt.refund)}.",
                messages.WARNING,
            )
        if receipt.replayed or receipt.refund.awaits_gateway:
            # Neither settled anything, so the settle hook did not
            # run; the refund already exists and only the request's own
            # decision still needs recording. This is its own commit: the
            # flip cannot ride (or be undone by) a settlement that is not
            # happening, and a hook failure leaves the request pending and
            # is logged rather than raised.
            try:
                with transaction.atomic():
                    on_settled(receipt)
            except Exception:
                logger.exception(
                    "Refund request %s: its approval could not be recorded.",
                    request_pk,
                )

    def _already_decided(self, request, request_pk):
        self.message_user(
            request,
            f"Refund request #{request_pk} was already decided; nothing to do.",
            messages.WARNING,
        )
