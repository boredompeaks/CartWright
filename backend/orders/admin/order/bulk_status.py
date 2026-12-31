"""The bulk fulfilment actions."""

from django.contrib import admin, messages
from django.db import transaction

from shipping import lifecycle as shipping_lifecycle

# The per-transition side-effect contract, shared with the JSON seam.
from ...events import notify_transition

# The fulfilment-dimension mapping and the trigger vocabulary for the writers.
from ...state import (
    ALLOWED_TRANSITIONS,
    TRIGGER_ADMIN_BULK_ACTION,
    fulfilment_for_status,
    precondition_failures,
)
from .transitions import LockedOrdersMixin, _append_status_event


class BulkStatusMixin(LockedOrdersMixin):
    """Mark confirmed, shipped or delivered."""

    def _bulk_set_status(self, request, queryset, new_status):
        allowed_from = [
            s for s, targets in ALLOWED_TRANSITIONS.items() if new_status in targets
        ]
        matched_pks = list(
            queryset.filter(status__in=allowed_from).values_list("pk", flat=True)
        )
        count = 0
        changed_pks = []
        # Rows skipped for unmet preconditions, kept separate from status skips
        # so each message reports its own true reason.
        precondition_skipped = []
        if matched_pks:
            with transaction.atomic():
                # The pk snapshot and the writes are two steps, so each row's
                # status is re-checked at write time under the row lock: an
                # out-of-set row can never be written, only counted as skipped.
                # Per-row saves also append one audit event each and fire
                # auto_now.
                orders = list(self._locked_orders(queryset, matched_pks))
                if new_status == "delivered":
                    shipping_lifecycle.lock_for_cod_delivery(
                        [order for order in orders if order.status in allowed_from]
                    )
                for order in orders:
                    if order.status not in allowed_from:
                        continue
                    # The precondition check under the row lock: a row that
                    # qualified at snapshot time but not now is skipped.
                    reasons = precondition_failures(order, new_status)
                    if reasons:
                        precondition_skipped.append(reasons)
                        continue
                    _append_status_event(
                        order,
                        from_status=order.status,
                        to_status=new_status,
                        actor=request.user,
                        trigger=TRIGGER_ADMIN_BULK_ACTION,
                    )
                    previous_status = order.status
                    order.status = new_status
                    order.fulfilment_status = fulfilment_for_status(new_status)
                    # updated_at rides update_fields explicitly: this Django
                    # leaves auto_now columns out unless listed.
                    order.save(
                        update_fields=["status", "fulfilment_status", "updated_at"]
                    )
                    if new_status == "delivered":
                        self._collect_cod(request, order)
                    # The side-effect hook rides the same atomic block; skips
                    # never reach it.
                    notify_transition(order, previous_status, new_status)
                    count += 1
                    changed_pks.append(order.pk)
        skipped = queryset.count() - count
        if count:
            self.log_bulk_action(
                request,
                self.get_queryset(request).filter(pk__in=changed_pks),
                f"Bulk action: status changed to {new_status}.",
            )
            self.message_user(
                request, f"{count} order(s) marked {new_status}.", messages.SUCCESS
            )
        if precondition_skipped:
            distinct_reasons = "; ".join(
                sorted({reason for row in precondition_skipped for reason in row})
            )
            self.message_user(
                request,
                f"{len(precondition_skipped)} order(s) skipped — '{new_status}' "
                f"preconditions unmet: {distinct_reasons}.",
                messages.WARNING,
            )
        if skipped - len(precondition_skipped):
            self.message_user(
                request,
                f"{skipped - len(precondition_skipped)} order(s) skipped — "
                f"their current status does not allow moving to '{new_status}'.",
                messages.WARNING,
            )

    @admin.action(description="Mark selected as confirmed")
    def mark_confirmed(self, request, queryset):
        self._bulk_set_status(request, queryset, "confirmed")

    @admin.action(description="Mark selected as shipped")
    def mark_shipped(self, request, queryset):
        self._bulk_set_status(request, queryset, "shipped")

    @admin.action(
        description="Mark selected as delivered (COD: records the cash as received)"
    )
    def mark_delivered(self, request, queryset):
        self._bulk_set_status(request, queryset, "delivered")
