from django.db.models import Expression

# Written once each; a save never regresses a committed stamp to NULL.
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

# Gateway-owned: written only at create or via update_fields on a locked row.
ORDER_GATEWAY_FIELDS = (
    "razorpay_order_id",
    "razorpay_order_minor_units",
    "razorpay_payment_id",
    "payment_status",
)

# Mint owner token/receipt/start, claimed under the row lock.
ORDER_SENTINEL_FIELDS = (
    "payment_mint_token",
    "payment_mint_receipt",
    "payment_mint_started_at",
)

# Never written by a full save, so a stale instance cannot erase them. The tax
# columns are a checkout-time snapshot.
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
            # Stripped on a full save; only a preserved timestamp can differ.
            written = tuple(self._mutated_excluded_fields())
        for name in written:
            if name in self.__dict__:
                baseline[name] = self.__dict__[name]
            else:
                baseline.pop(name, None)
