from django.contrib import admin, messages
from django.db import transaction
from django.utils import timezone

from common.admin import RoleAwareModelAdmin
from common.saved_filters import SavedFilterMixin

# Called through the module so tests can patch cancel_shipment_booking.
from shipping import lifecycle as shipping_lifecycle

from ...events import notify_transition
from ...models import Order
from ...state import (
    ALLOWED_TRANSITIONS,
    CAPTURED_MONEY_PAYMENT_STATUSES,
    TRIGGER_ADMIN_CHANGE_FORM,
    fulfilment_for_status,
    precondition_failures,
    transition_allowed,
)
from .bulk_status import BulkStatusMixin
from .cancellation import CancellationMixin
from .documents import GstDocumentsMixin
from .export import CsvExportMixin
from .inlines import OrderItemInline
from .packing import PackingQueueMixin
from .refund_action import RefundActionMixin
from .transitions import _append_status_event, release_stock_holds

SHORT_ADDRESS_MAX_LENGTH = 40
_REFUND_ROUTE = "POST /api/v1/admin/orders/<id>/refund/"


def _status_change_refusal(order, old):
    """Why the admin may not move ``order`` from ``old`` to its new status."""
    new = order.status
    # T-20261210-006: captured money on a pending order returns through the
    # refund seam, as at the API door.
    if (
        old == "pending"
        and new == "cancelled"
        and order.payment_status in CAPTURED_MONEY_PAYMENT_STATUSES
    ):
        return (
            "cannot cancel — a captured payment is held against this order. "
            f"Issue a refund via {_REFUND_ROUTE}."
        )
    # #166: a queued capture is charged but unapplied; cancelling strands it with
    # no refund path. Every cancel door refuses here because Order.save refuses
    # too, and its ValueError would be a 500.
    if old != "cancelled" and new == "cancelled" and order.has_queued_capture():
        return (
            "cannot cancel — a captured payment is queued against this order "
            "and has not been applied yet. Wait for the queued capture to "
            f"settle, then refund via {_REFUND_ROUTE} if needed."
        )
    if not transition_allowed(old, new):
        allowed = ", ".join(sorted(ALLOWED_TRANSITIONS[old])) or "nothing"
        hint = (
            f"Cancelling a paid order needs a refund — issue one via {_REFUND_ROUTE}."
            if old in ("confirmed", "shipped", "delivered")
            else ""
        )
        return f"cannot move from '{old}' to '{new}'. Allowed from '{old}': {allowed}. {hint}"
    # The edge existing is not enough; the row must also qualify.
    reasons = precondition_failures(order, new)
    if reasons:
        return f"cannot move to '{new}' — " + "; ".join(reasons) + "."
    return None


@admin.register(Order)
class OrderAdmin(
    PackingQueueMixin,
    BulkStatusMixin,
    CancellationMixin,
    RefundActionMixin,
    GstDocumentsMixin,
    CsvExportMixin,
    SavedFilterMixin,
    RoleAwareModelAdmin,
):
    """Orders come from checkout, so the admin never adds or deletes them."""

    # Least privilege: support fulfils and cancels, finance reads. No add or
    # delete: orders originate from checkout and a hard delete would bypass the
    # status flow.
    capability_map = {
        "view": "orders.read",
        "add": None,
        "change": "orders.fulfill",
        "delete": None,
    }
    action_capabilities = {
        "mark_confirmed": "orders.fulfill",
        "mark_shipped": "orders.fulfill",
        "mark_delivered": "orders.fulfill",
        "cancel_pending": "orders.cancel",
        "export_csv": "orders.read",
        # Finance's call: hidden from support and refused if POSTed directly.
        "issue_refund": "refunds.create",
    }
    confirmation_required_actions = frozenset({"cancel_pending"})
    # Mirrors AdjustStockForm: the cancellation is audited with the operator's
    # words.
    confirmation_reason_actions = frozenset({"cancel_pending"})
    list_display = (
        "id",
        "order_number",
        "user",
        "full_name",
        "short_address",
        "status",
        "total_amount",
        "discount_amount",
        "currency",
        "coupon",
        "payment_ref",
        "created_at",
        # The still-unwritten event stamps stay off until their writers land.
        "paid_at",
        "cancelled_at",
    )
    list_editable = ("status",)
    list_filter = ("status", "created_at")
    # Customer search terms; deliberately not in scoped_search_fields, so the
    # packing queue cannot probe customers.
    search_fields = ("order_number",) + (
        "id",
        "user__username",
        "user__email",
        "guest_email",
        "full_name",
        "phone",
        "address",
    )
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    list_per_page = 25
    inlines = (OrderItemInline,)
    actions = (
        "mark_confirmed",
        "mark_shipped",
        "mark_delivered",
        "cancel_pending",
        "export_csv",
        "issue_refund",
    )
    readonly_fields = (
        "created_at",
        "updated_at",
        # Editing an event stamp would falsify the lifecycle record.
        "paid_at",
        "fulfilled_at",
        "shipped_at",
        "delivered_at",
        "cancelled_at",
        "refunded_at",
        "total_amount",
        "discount_amount",
        "tax_amount",
        "tax_inclusive",
        "currency",
        "coupon",
        "razorpay_order_id",
        "razorpay_payment_id",
        "gst_invoice",
    )
    fieldsets = (
        (
            "Customer",
            # guest_email sits with the account it stands in for on a guest
            # order.
            {"fields": ("user", "guest_email", "full_name", "phone")},
        ),
        ("Delivery address", {"fields": ("address", "city", "state", "pincode")}),
        ("GST invoice", {"fields": ("gst_invoice",)}),
        (
            "Payment (server-computed — read only)",
            {
                "fields": (
                    "status",
                    "total_amount",
                    "discount_amount",
                    "tax_amount",
                    "tax_inclusive",
                    "currency",
                    "coupon",
                    "razorpay_order_id",
                    "razorpay_payment_id",
                )
            },
        ),
        (
            "Timestamps",
            {
                "fields": (
                    "created_at",
                    "updated_at",
                    "paid_at",
                    "fulfilled_at",
                    "shipped_at",
                    "delivered_at",
                    "cancelled_at",
                    "refunded_at",
                )
            },
        ),
    )

    @admin.display(description="Address")
    def short_address(self, obj):
        """One-line, bounded preview so a long address cannot crowd out money
        columns.
        """
        address = " ".join((obj.address or "").split())
        if len(address) <= SHORT_ADDRESS_MAX_LENGTH:
            return address
        return f"{address[: SHORT_ADDRESS_MAX_LENGTH - 1].rstrip()}…"

    @admin.display(description="Payment ref")
    def payment_ref(self, obj):
        return obj.razorpay_payment_id or "—"

    def get_urls(self):
        return self.refund_urls() + self.document_urls() + super().get_urls()

    def _status_change_blocked(self, request, obj, old):
        refusal = _status_change_refusal(obj, old)
        if refusal:
            self.message_user(request, f"Order #{obj.pk}: {refusal}", messages.ERROR)
            return True
        # A set event time is never mutated.
        if obj.status == "cancelled" and obj.cancelled_at is None:
            obj.cancelled_at = timezone.now()
        return False

    def save_model(self, request, obj, form, change):
        old = None
        if change:
            # #166: a capture webhook queues its event under this same row lock,
            # so check and write cannot interleave with its commit. The admin
            # views are atomic, so the lock holds until they commit.
            with transaction.atomic():
                locked = Order.objects.select_for_update().get(pk=obj.pk)
                old = locked.status
                # Refresh, do not assign: Order.save rejects an edit of this
                # gateway-owned field, and the guards must not read a stale one.
                obj.refresh_from_db(fields=["payment_status"])
                if self._status_change_blocked(request, obj, old):
                    return
        # Fulfilment follows a status change only. #66 slice 4: parcels can leave
        # a row partially fulfilled, and an unrelated save must not promote it.
        if not change or old != obj.status:
            obj.fulfilment_status = fulfilment_for_status(obj.status)
        else:
            obj.fulfilment_status = locked.fulfilment_status
        # Transition and audit row commit together, even if a caller is not
        # atomic. A same-status save is a replay and records nothing.
        with transaction.atomic():
            super().save_model(request, obj, form, change)
            if change and old != obj.status:
                _append_status_event(
                    obj,
                    from_status=old,
                    to_status=obj.status,
                    actor=request.user,
                    trigger=TRIGGER_ADMIN_CHANGE_FORM,
                )
                if obj.status == "cancelled":
                    release_stock_holds(obj)
                notify_transition(obj, old, obj.status)
        # F2: tell carriers after the commit; an outage is logged, never a
        # rollback. PR215-delta1: only the transition cancels, not a re-save.
        if change and old != obj.status and obj.status == "cancelled":
            for shipment in obj.shipments.all():
                shipping_lifecycle.cancel_shipment_booking(shipment)
