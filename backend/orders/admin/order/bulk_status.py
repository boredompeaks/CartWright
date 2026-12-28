from django.contrib import admin, messages
from django.db import transaction

from ...state import ALLOWED_TRANSITIONS, precondition_failures
from .transitions import apply_bulk_status


class BulkStatusMixin:
    """The mark confirmed, shipped and delivered actions."""

    @staticmethod
    def _locked_orders(queryset, pks):
        """Lock the snapshot pks. select_related(None) matters: the changelist
        joins nullable user and coupon, PostgreSQL rejects FOR UPDATE on that
        side of an outer join and SQLite silently drops it.
        """
        return (
            queryset.filter(pk__in=pks)
            .select_related(None)
            .select_for_update()
            .order_by("pk")
        )

    def _bulk_set_status(self, request, queryset, new_status):
        allowed_from = [
            s for s, targets in ALLOWED_TRANSITIONS.items() if new_status in targets
        ]
        matched_pks = list(
            queryset.filter(status__in=allowed_from).values_list("pk", flat=True)
        )
        changed_pks = []
        unmet = []
        if matched_pks:
            with transaction.atomic():
                # The pk snapshot and the write are two steps: re-check status
                # and preconditions under the row lock.
                for order in self._locked_orders(queryset, matched_pks):
                    if order.status not in allowed_from:
                        continue
                    reasons = precondition_failures(order, new_status)
                    if reasons:
                        unmet.append(reasons)
                        continue
                    apply_bulk_status(order, new_status, actor=request.user)
                    changed_pks.append(order.pk)
        self._report_bulk_status(request, queryset, new_status, changed_pks, unmet)

    def _report_bulk_status(self, request, queryset, new_status, changed_pks, unmet):
        count = len(changed_pks)
        not_allowed = queryset.count() - count - len(unmet)
        if count:
            self.log_bulk_action(
                request,
                self.get_queryset(request).filter(pk__in=changed_pks),
                f"Bulk action: status changed to {new_status}.",
            )
            self.message_user(
                request, f"{count} order(s) marked {new_status}.", messages.SUCCESS
            )
        if unmet:
            distinct_reasons = "; ".join(
                sorted({reason for row in unmet for reason in row})
            )
            self.message_user(
                request,
                f"{len(unmet)} order(s) skipped — '{new_status}' "
                f"preconditions unmet: {distinct_reasons}.",
                messages.WARNING,
            )
        if not_allowed:
            self.message_user(
                request,
                f"{not_allowed} order(s) skipped — "
                f"their current status does not allow moving to '{new_status}'.",
                messages.WARNING,
            )

    @admin.action(description="Mark selected as confirmed")
    def mark_confirmed(self, request, queryset):
        self._bulk_set_status(request, queryset, "confirmed")

    @admin.action(description="Mark selected as shipped")
    def mark_shipped(self, request, queryset):
        self._bulk_set_status(request, queryset, "shipped")

    @admin.action(description="Mark selected as delivered")
    def mark_delivered(self, request, queryset):
        self._bulk_set_status(request, queryset, "delivered")
