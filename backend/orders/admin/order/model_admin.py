"""OrderAdmin: the grid, the change form and its guarded save."""

from functools import partial

from django.contrib import admin, messages
from django.db import transaction
from django.urls import path
from django.utils import timezone

from common.admin import RoleAwareModelAdmin
from common.saved_filters import SavedFilterMixin

# The admin cancel writers release the checkout's stock holds with the same
# vocabulary the API twin uses.
from products.models import StockReservation

# Carrier cancel is called through the module so tests patching
# ``shipping.lifecycle.cancel_shipment_booking`` keep their seam.
from shipping import lifecycle as shipping_lifecycle

from ...events import notify_transition
from ...models import Order
from ...state import (
    ALLOWED_TRANSITIONS,
    CAPTURED_MONEY_PAYMENT_STATUSES,
    COD_COLLECTED_ADVICE,
    TRIGGER_ADMIN_CHANGE_FORM,
    fulfilment_for_status,
    precondition_failures,
    transition_allowed,
)
from ...views.invoice import credit_note_download, invoice_download
from .bulk_status import BulkStatusMixin
from .cancellation import CancellationMixin
from .cod_delivery import CodDeliveryMixin
from .documents import GstDocumentsMixin
from .export import CsvExportMixin
from .inlines import OrderItemInline
from .packing import PackingViewMixin
from .refund_action import RefundActionMixin
from .transitions import _append_status_event

# SPEC-A-ADDR: the changelist shows enough of the destination to identify a
# parcel; the full value stays in the change form. Named once so the display
# and its test cannot drift to different widths.
SHORT_ADDRESS_MAX_LENGTH = 40


@admin.register(Order)
class OrderAdmin(
    CodDeliveryMixin,
    PackingViewMixin,
    BulkStatusMixin,
    CancellationMixin,
    RefundActionMixin,
    GstDocumentsMixin,
    CsvExportMixin,
    SavedFilterMixin,
    RoleAwareModelAdmin,
):
    # The saved-view bar sits ahead of RoleAwareModelAdmin so it wraps whichever
    # changelist_view branch runs.
    # Least privilege: support fulfils and cancels, finance reads. Add/delete
    # stay capability-less because orders originate from checkout and a hard
    # delete would bypass the legal status flow.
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
        # Money movement is finance's call: absent from support's dropdown and a
        # directly POSTed name is refused.
        "issue_refund": "refunds.create",
    }
    # Irreversible status change on a financial record, so it must be explicitly
    # confirmed.
    confirmation_required_actions = frozenset({"cancel_pending"})
    # The only confirmed action that asks why, mirroring AdjustStockForm's
    # reason capture so a cancellation is audited with the operator's words.
    confirmation_reason_actions = frozenset({"cancel_pending"})
    list_display = (
        "id",
        "order_number",
        "user",
        "full_name",
        # The destination at a glance; the change form keeps the full value.
        "short_address",
        "status",
        "total_amount",
        "discount_amount",
        "currency",
        "coupon",
        "payment_ref",
        "created_at",
        # The two live business-event stamps; the still-unwritten events stay
        # off the changelist until their writers land.
        "paid_at",
        "cancelled_at",
    )
    list_editable = ("status",)
    list_filter = ("status", "created_at")
    # guest_email and address join the customer search terms, but deliberately
    # stay out of scoped_search_fields: the packing queue may read the
    # destination, never use it as a customer probe.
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
        # Admin edits would falsify the lifecycle record, so every event stamp
        # renders read-only.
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
            # guest_email rides the Customer group so staff read the same field
            # that identifies a guest order, next to the account it replaces.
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
        """A one-line preview of the delivery address for the grid.

        Newlines and whitespace runs are collapsed for the single table cell,
        and the length is bounded so one long address cannot crowd out the
        money columns beside it.
        """
        address = " ".join((obj.address or "").split())
        if len(address) <= SHORT_ADDRESS_MAX_LENGTH:
            return address
        return f"{address[: SHORT_ADDRESS_MAX_LENGTH - 1].rstrip()}…"

    @admin.display(description="Payment ref")
    def payment_ref(self, obj):
        return obj.razorpay_payment_id or "—"

    def get_urls(self):
        """The refund action's own input page.

        The action opens this page instead of executing because a refund needs
        amount and reason - the page IS the confirmation step; the capability is
        re-checked in the view because "is_staff" is not the authority on money
        movement.
        """
        urls = super().get_urls()
        custom = [
            path(
                "<path:object_id>/issue-refund/",
                self.admin_site.admin_view(self.issue_refund_view),
                name="orders_order_issue_refund",
            )
        ]
        custom.extend(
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
        )
        return custom + urls

    def _status_change_blocked(self, request, obj, old):
        """Whether the machine or its preconditions refuse this admin move.

        The message and the abort stay in one place so the change form and
        the bulk action cannot disagree about why a move was refused. A
        legal cancellation stamps ``cancelled_at`` here, exactly once.
        """
        # task: T-20261210-006 — the change form must not cancel a
        # pending-plus-captured order as unpaid either; its captured
        # money returns through the refund seam, like the API door.
        if (
            old == "pending"
            and obj.status == "cancelled"
            and obj.payment_status in CAPTURED_MONEY_PAYMENT_STATUSES
        ):
            self.message_user(
                request,
                f"Order #{obj.pk}: cannot cancel — a captured payment is "
                f"held against this order. Issue a refund via "
                f"POST /api/v1/admin/orders/<id>/refund/.",
                messages.ERROR,
            )
            return True
        # #166: a queued capture is charged money not yet applied; cancelling
        # would strand it with no refund path until the event settles. Every
        # cancel door (not just pending) answers with an envelope: Order.save
        # refuses the same combo, and a ValueError here would be a 500.
        if (
            old != "cancelled"
            and obj.status == "cancelled"
            and obj.has_queued_capture()
        ):
            self.message_user(
                request,
                f"Order #{obj.pk}: cannot cancel — a captured payment is "
                f"queued against this order and has not been applied yet. "
                f"Wait for the queued capture to settle, then refund via "
                f"POST /api/v1/admin/orders/<id>/refund/ if needed.",
                messages.ERROR,
            )
            return True
        if (
            old != "cancelled"
            and obj.status == "cancelled"
            and obj.payment_status == "cod_collected"
        ):
            self.message_user(
                request,
                f"Order #{obj.pk}: cannot cancel — cash on delivery is already "
                f"recorded for it. {COD_COLLECTED_ADVICE}",
                messages.ERROR,
            )
            return True
        if not transition_allowed(old, obj.status):
            allowed = ", ".join(sorted(ALLOWED_TRANSITIONS[old])) or "nothing"
            self.message_user(
                request,
                f"Order #{obj.pk}: cannot move from '{old}' to '{obj.status}'. "
                f"Allowed from '{old}': {allowed}. "
                + (
                    "Cancelling a paid order needs a refund — issue "
                    "one via POST /api/v1/admin/orders/<id>/refund/."
                    if old in ("confirmed", "shipped", "delivered")
                    else ""
                ),
                messages.ERROR,
            )
            return True
        # The machine gate says the edge exists; the preconditions say the
        # row qualifies. An unmet precondition aborts the save like an
        # illegal edge.
        precondition_reasons = precondition_failures(obj, obj.status)
        if precondition_reasons:
            self.message_user(
                request,
                f"Order #{obj.pk}: cannot move to '{obj.status}' — "
                + "; ".join(precondition_reasons)
                + ".",
                messages.ERROR,
            )
            return True
        # The is-none guard keeps an existing value: a set event time is
        # never mutated.
        if obj.status == "cancelled" and obj.cancelled_at is None:
            obj.cancelled_at = timezone.now()
        return False

    def save_model(self, request, obj, form, change):
        old = None
        if change:
            # Lock the row before the eligibility re-read (#166 review): a
            # capture webhook commits its queued event under this same lock,
            # so check-and-write cannot interleave with that commit. The
            # admin change surfaces already run inside an atomic block, so
            # the lock holds to commit; the fresh payment_status keeps the
            # held/queued guards off a stale form instance.
            with transaction.atomic():
                locked = Order.objects.select_for_update().get(pk=obj.pk)
                old = locked.status
                # Re-baseline (not just assign) the gateway-owned field, or
                # Order.save would reject the sync as a forbidden edit.
                obj.refresh_from_db(fields=["payment_status"])
                if self._status_change_blocked(request, obj, old):
                    return  # abort the save; status unchanged
        # The fulfilment dimension rides a STATUS change. A same-status edit
        # (customer details, notes) must not re-derive it from the legacy map:
        # since #66 slice 4 a parcel aggregate can leave the row partially
        # fulfilled, and an unrelated save would promote it to fulfilled.
        # Manual transitions keep the parcel-less fallback mapping.
        if not change or old != obj.status:
            obj.fulfilment_status = fulfilment_for_status(obj.status)
        else:
            obj.fulfilment_status = locked.fulfilment_status
        # The transition and its audit row commit together; the explicit block
        # keeps rollback-together local even if a future caller invokes
        # save_model outside the admin's own atomic. Self-transitions are
        # replays, not transitions - no event.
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
                # A cancelled checkout releases its holds in this same
                # transaction, so units return to available-to-sell immediately
                # rather than at the TTL sweep; the active-only filter is a
                # no-op on already-released holds.
                if obj.status == "cancelled":
                    obj.stock_reservations.filter(
                        status=StockReservation.Status.ACTIVE
                    ).update(status=StockReservation.Status.RELEASED)
                if obj.status == "delivered":
                    self._collect_cod(
                        request, Order.objects.select_for_update().get(pk=obj.pk)
                    )
                # The side-effect hook rides the same atomic block, after the
                # transition and its audit row.
                notify_transition(obj, old, obj.status)
        # The admin views are atomic, and a grid save may hold stock locks for
        # another row, so carriers are called only once it all commits. Only
        # the transition fires, not re-saves.
        if change and old != obj.status and obj.status == "cancelled":
            for shipment in obj.shipments.all():
                transaction.on_commit(
                    partial(shipping_lifecycle.cancel_shipment_booking, shipment),
                    robust=True,
                )
