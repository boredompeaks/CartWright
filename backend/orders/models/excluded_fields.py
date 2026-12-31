from django.db.models import Expression

# The business-event stamps, written once each. A save must never regress
# a committed stamp to NULL just because the saving instance was loaded
# before the event committed (see Order._preserve_committed_timestamps).
ORDER_EVENT_TIMESTAMP_FIELDS = (
    "paid_at",
    "held_for_refund_at",
    "fulfilled_at",
    "shipped_at",
    "delivered_at",
    "cancelled_at",
    "refunded_at",
    "coupon_capped_at",
)

# Gateway-owned columns (task: PR178-delta2): every legit writer stores them
# via update_fields on a locked row or at create, never via a full save.
ORDER_GATEWAY_FIELDS = (
    "razorpay_order_id",
    "razorpay_order_minor_units",
    "razorpay_payment_id",
    "payment_status",
)

# Two-phase mint sentinel (task: PR178-delta3): the owner token/receipt/start
# claimed under the row lock before the unlocked provider call. Gateway-mint
# owned like the fields above, so full saves must never clobber it either.
ORDER_SENTINEL_FIELDS = (
    "payment_mint_token",
    "payment_mint_receipt",
    "payment_mint_started_at",
)

# Full saves write none of these (task: PR178-delta3): gateway + sentinel as
# above, plus paid_at and held_for_refund_at -- every writer of those stamps
# uses update_fields on a locked row, so excluding them makes the stale-save
# erasure race impossible instead of relying on the preservation SELECT.
# The frozen tax columns join them for the same reason: checkout writes them
# once beside total_amount and no later full save may rewrite a snapshot.
ORDER_FULL_SAVE_EXCLUDED_FIELDS = (
    ORDER_GATEWAY_FIELDS
    + ORDER_SENTINEL_FIELDS
    + ("paid_at", "held_for_refund_at", "tax_amount", "tax_inclusive")
)


class ExcludedFieldBaseline:
    """Remember excluded columns as loaded.

    This lets a full save tell a stale copy (dropped) from a deliberate edit
    (refused). Mix in ahead of ``models.Model``.
    """

    # task: PR178-delta4 -- baseline of excluded fields as loaded, so a full
    # save can tell a stale copy (strip) from a deliberate in-memory edit (raise).
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._loaded_excluded_values = self._capture_loaded_excluded_values()

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        instance = super().from_db(db, field_names, values, **kwargs)
        instance._loaded_excluded_values = instance._capture_loaded_excluded_values()
        return instance

    def _capture_loaded_excluded_values(self):
        # Absent from __dict__ means deferred (not loaded): no baseline entry.
        return {
            name: self.__dict__[name]
            for name in ORDER_FULL_SAVE_EXCLUDED_FIELDS
            if name in self.__dict__
        }

    def refresh_from_db(self, using=None, fields=None, from_queryset=None):
        requested = None if fields is None else set(fields)
        super().refresh_from_db(
            using=using, fields=requested, from_queryset=from_queryset
        )
        # Re-baseline only fields this refresh actually reloaded.
        baseline = self.__dict__.setdefault("_loaded_excluded_values", {})
        refreshed = ORDER_FULL_SAVE_EXCLUDED_FIELDS if requested is None else requested
        for name in ORDER_FULL_SAVE_EXCLUDED_FIELDS:
            if name in refreshed and name in self.__dict__:
                baseline[name] = self.__dict__[name]

    def _excluded_field_changed(self, name, baseline):
        if name not in self.__dict__:
            return False  # still deferred, hence untouched
        if name not in baseline:
            return True  # assigned where nothing was loaded
        current = self.__dict__[name]
        if current is baseline[name]:
            return False
        return isinstance(current, Expression) or current != baseline[name]

    def _mutated_excluded_fields(self):
        baseline = self.__dict__.get("_loaded_excluded_values", {})
        return [
            name
            for name in ORDER_FULL_SAVE_EXCLUDED_FIELDS
            if self._excluded_field_changed(name, baseline)
        ]

    def _rebaseline_excluded_after_save(self, adding, update_fields):
        baseline = self.__dict__.setdefault("_loaded_excluded_values", {})
        if adding:
            written: tuple[str, ...] = ORDER_FULL_SAVE_EXCLUDED_FIELDS
        elif update_fields is not None:
            written = tuple(
                name
                for name in ORDER_FULL_SAVE_EXCLUDED_FIELDS
                if name in update_fields
            )
        else:
            # Stripped on a full save; only a timestamp _preserve filled differs.
            written = tuple(self._mutated_excluded_fields())
        for name in written:
            if name in self.__dict__:
                baseline[name] = self.__dict__[name]
            else:
                baseline.pop(name, None)
