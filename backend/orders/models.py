import copy
import hashlib
from collections import namedtuple
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Exists, Expression, ExpressionWrapper, F, OuterRef, Q, Sum
from django.db.models.fields.json import KT
from django.utils import timezone

from common.money import quantize_money
from products.models import Product, ProductVariant, StockMovement, StockReservation

# Named imports: a plain ``from . import state`` would be shadowed inside the
# Order class body by its address ``state`` field.
from .state import (
    CAPTURED_MONEY_PAYMENT_STATUSES,
    FULFILMENT_STATUS_CHOICES,
    PAYMENT_CAPTURED,
    PAYMENT_METHOD_CHOICES,
    PAYMENT_METHOD_COD,
    PAYMENT_METHOD_PREPAID,
    PAYMENT_STATUS_CHOICES,
    STATUS_CHOICES,
    STATUS_EVENT_TRIGGERS,
    STRANDED_PAYMENT_STATUSES,
    WEBHOOK_EVENT_CAPTURED,
    fulfilment_transition_allowed,
    joint_guard_failures,
    payment_transition_allowed,
    precondition_failures,
    register_transition_preconditions,
    transition_allowed,
)


def default_currency():
    """Store-config-driven currency for new money-bearing rows.

    A callable default so a deployment can retune DEFAULT_CURRENCY without a
    code change; the 0008 backfill stamps existing rows with 'INR', so
    migrations stay deterministic.
    """
    return settings.DEFAULT_CURRENCY


class Coupon(models.Model):
    # Carries NO merchandise discount: it waives the order's shipping charge.
    # A single symbol, so the choice value and the checkout comparison cannot
    # drift apart.
    FREE_SHIPPING = "free_shipping"

    DISCOUNT_TYPES = [
        ("percentage", "Percentage"),
        ("fixed", "Fixed Amount"),
        (FREE_SHIPPING, "Free Shipping"),
    ]

    code = models.CharField(max_length=50, unique=True)

    discount_type = models.CharField(max_length=20, choices=DISCOUNT_TYPES)

    discount_value = models.DecimalField(max_digits=10, decimal_places=2)

    minimum_order_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=0
    )

    maximum_discount = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )

    active = models.BooleanField(default=True)

    valid_from = models.DateTimeField()

    valid_until = models.DateTimeField()

    usage_limit = models.PositiveIntegerField(null=True, blank=True)

    used_count = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.code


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

# The three lifecycle columns a queryset write cannot machine-check (#66
# slice): refused in update()/bulk_update(); instance save() edge-checks
# all three against the stored row.
ORDER_QS_REFUSED_COLUMNS = ("status", "payment_status", "fulfilment_status")


class OrderQuerySet(models.QuerySet):
    """Refuse bulk writes to the lifecycle columns (ReturnRequest precedent)."""

    def update(self, **kwargs):
        refused = [c for c in ORDER_QS_REFUSED_COLUMNS if c in kwargs]
        if refused:
            raise ValueError(
                "Order queryset update() refuses lifecycle column(s) "
                + ", ".join(refused)
                + "; move them through an instance save() on a locked row, "
                "which checks the state machine."
            )
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        fields = list(fields)
        refused = [c for c in ORDER_QS_REFUSED_COLUMNS if c in fields]
        if refused:
            raise ValueError(
                "Order queryset bulk_update() refuses lifecycle column(s) "
                + ", ".join(refused)
                + "; move them through an instance save() on a locked row, "
                "which checks the state machine."
            )
        return super().bulk_update(objs, fields, batch_size=batch_size)


TaxComponent = namedtuple("TaxComponent", "tax_kind rate amount currency")


class Order(models.Model):
    """A checkout-created purchase.

    The sequential ``id`` stays the internal key while ``order_number`` is the
    customer-facing reference (a guest checkout keys on it plus
    ``guest_token``). A row is EITHER an account order or a guest order, never
    a hybrid, and the Meta constraints below make that a database fact.
    """

    # Single-sourced in orders.state; kept for existing consumers.
    STATUS_CHOICES = STATUS_CHOICES

    objects = OrderQuerySet.as_manager()

    # Minted inside create_order's atomic block; nullable by design (the 0006
    # backfill fills existing rows), and the unique index doubles as the
    # generation concurrency authority.
    order_number = models.CharField(
        max_length=20,  # 17 for ORD-YYYY-XXXXXXXX + headroom for format drift
        null=True,
        blank=True,
        unique=True,
    )

    # [R-1.13] SPEC-1-B04: nullable because a guest checks out without an
    # account (spec line 74). PROTECT, never CASCADE: an order is a financial
    # record under docs/retention.md, so erasing the person must deidentify
    # the account row and keep the order (with its payments and refunds) the
    # tax and dispute windows require. Deleting an account that owns an order
    # is refused rather than silently destroying the sale; a guest row has no
    # account to protect.
    user = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name="orders",
        null=True,
        blank=True,
    )

    # The guest's own identity, validated on the anonymous checkout path;
    # blank '' keeps account orders at one unambiguous value.
    guest_email = models.EmailField(
        max_length=254,
        blank=True,
        default="",
    )

    # The guest's retrieval credential: possession is the ONLY authorization to
    # read a guest order (there is no session to check), so it must be
    # unguessable and globally unique - two orders sharing a token would make
    # the lookup ambiguous. NULL for account orders, so the unique index stays
    # safe. Disclosed ONLY in the minting checkout 201 and, after a claim-code
    # recovery (#82, GuestClaimCode), once in the claim response that rotates
    # it; never in a URL, a log line, an email or a default serializer read.
    guest_token = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        unique=True,
    )

    full_name = models.CharField(max_length=150)

    phone = models.CharField(max_length=15)

    address = models.TextField()

    city = models.CharField(max_length=100)

    state = models.CharField(max_length=100)

    pincode = models.CharField(max_length=10)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")

    # The lifecycle split into explicit dimensions; ``status`` above remains the
    # compat surface and writers keep these in sync via
    # orders.state.LEGACY_STATUS_DIMENSIONS. No db_index until measured query
    # patterns ask for one.
    payment_status = models.CharField(
        max_length=20,
        choices=PAYMENT_STATUS_CHOICES,
        default="pending",
        help_text="Payment dimension of the lifecycle (spec 10.2).",
    )
    fulfilment_status = models.CharField(
        max_length=20,
        choices=FULFILMENT_STATUS_CHOICES,
        default="unfulfilled",
        help_text="Fulfilment dimension of the lifecycle (spec 10.2).",
    )

    # Prepaid (capture before fulfilment) or COD (collected at delivery);
    # the machine reads it to pick the shipped-precondition variant. Written
    # at checkout (orders.views.checkout); a COD row starts cod_pending and
    # the method never changes afterwards.
    payment_method = models.CharField(
        max_length=20,
        choices=PAYMENT_METHOD_CHOICES,
        default=PAYMENT_METHOD_PREPAID,
        help_text="How the order intends to pay (spec 10.1 COD mandate).",
    )

    coupon = models.ForeignKey(
        Coupon, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders"
    )

    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    total_amount = models.DecimalField(max_digits=10, decimal_places=2)

    # The amount is the money record and the method its label: it stays exactly
    # as priced even if the method is retired. SET_NULL, not PROTECT, so
    # retiring an option never blocks on the orders that used it.
    shipping_method = models.ForeignKey(
        "shipping.ShippingMethod",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="orders",
    )

    # Frozen label, so hard-deleting a ShippingMethod cannot erase a historical
    # order's delivery option; DEACTIVATION is how options are retired. Set once
    # at checkout and never mutated; empty when no shipping was configured.
    shipping_method_code = models.CharField(
        max_length=40,  # ShippingMethod.code width, so the label always fits
        blank=True,
        default="",
    )

    # Zero is a real charge both before shipping was configured and on a
    # free-shipping order, told apart by whether shipping_method is set.
    shipping_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )

    # Copy of the frozen OrderTaxLine total. ``tax_inclusive``: it is already
    # inside total_amount rather than added to it.
    tax_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        db_default=Decimal("0.00"),
    )
    tax_inclusive = models.BooleanField(default=True, db_default=True)

    # total_amount and discount_amount are denominated in this code; the
    # gateway payload and serializers read it here instead of assuming INR.
    currency = models.CharField(
        max_length=3,  # ISO 4217 code width
        default=default_currency,
    )

    razorpay_order_id = models.CharField(
        max_length=100, blank=True, null=True, unique=True
    )
    # Minor units the provider intent was created for. NULL is a legacy row:
    # before this marker, intents were always created at 2-dp x100, which is
    # still correct for two-decimal currencies.
    razorpay_order_minor_units = models.PositiveBigIntegerField(null=True, blank=True)
    razorpay_payment_id = models.CharField(
        max_length=100, blank=True, null=True, unique=True
    )

    # Two-phase mint sentinel (task: PR178-delta3): all three set together
    # under the row lock by the mint owner, cleared together at finalize; a
    # pending row means a provider mint is (or was) in flight for receipt.
    payment_mint_token = models.CharField(max_length=64, null=True, blank=True)
    payment_mint_receipt = models.CharField(max_length=64, null=True, blank=True)
    payment_mint_started_at = models.DateTimeField(null=True, blank=True)

    # Set once by create_order when the client sent an Idempotency-Key header;
    # uniqueness is scoped per user (a reused key on another account is an
    # independent submission) and NULLs stay distinct. No expiry: the key lives
    # with the order it deduped.
    idempotency_key = models.CharField(
        max_length=128,
        null=True,
        blank=True,
    )

    # Each is NULL until the event happens, written once and never mutated;
    # historical rows stay NULL because their times are unknowable. No index
    # until a measured query pattern asks for one.
    paid_at = models.DateTimeField(null=True, blank=True)
    # Set once by bind_held_capture (the sole held writer); retained after
    # settlement as "was held" evidence, never cleared (#66 slice).
    held_for_refund_at = models.DateTimeField(null=True, blank=True)
    fulfilled_at = models.DateTimeField(null=True, blank=True)
    shipped_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)
    # wt38-delta1 (#236): written once at COD collection when the coupon
    # was already at its limit and this redemption could not enter
    # ``used_count``. The row stays keyed to the capped redemption so
    # effective usage (used_count + capped rows) keeps counting it --
    # notably after staff later raise ``usage_limit``.
    coupon_capped_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # The spec 8.3 starting set; the remaining prescribed indexes are
        # satisfied by unique constraints and deliberately not duplicated.
        indexes = [
            models.Index(
                fields=["user", "-created_at"],
                name="orders_user_created_idx",
            ),
            models.Index(
                fields=["status", "created_at"],
                name="orders_status_created_idx",
            ),
            # The admin order book pages newest-first (ORDER BY created_at DESC,
            # id DESC LIMIT n); without this it sorts the whole table per page.
            models.Index(
                fields=["-created_at", "-id"],
                name="orders_created_id_desc_idx",
            ),
        ]
        constraints = [
            # The concurrency authority for keyed checkout replays: create_order
            # probes under the user-row lock, and this is the last-resort
            # guarantee one user cannot hold two orders for one key.
            models.UniqueConstraint(
                fields=["user", "idempotency_key"],
                name="orders_user_idem_key_uidx",
            ),
            # The guest twin: a guest row's user is NULL, so without this a
            # keyed guest replay would have no database authority at all.
            models.UniqueConstraint(
                fields=["guest_email", "idempotency_key"],
                condition=Q(user__isnull=True),
                name="orders_guest_idem_key_uidx",
            ),
            # The two-owner invariant as a database fact: account order or guest
            # order, never neither and never both.
            models.CheckConstraint(
                condition=(
                    Q(user__isnull=True, guest_email__gt="", guest_token__isnull=False)
                    | Q(user__isnull=False, guest_email="", guest_token__isnull=True)
                ),
                name="orders_account_xor_guest_ck",
            ),
        ]

    def tax_components(self):
        """The frozen snapshot summed by component and rate; never re-quoted."""
        if not self.tax_amount:
            return []
        totals: dict[tuple[str, str], Decimal] = {}
        for line in self.tax_lines.all():
            if line.tax_amount:
                key = (line.tax_kind, f"{line.rate.normalize():f}")
                totals[key] = totals.get(key, Decimal("0.00")) + line.tax_amount
        return [
            TaxComponent(kind, rate, amount, self.currency)
            for (kind, rate), amount in totals.items()
        ]

    def __str__(self):
        # `user` is nullable, so the label must not crash for a guest row.
        return f"Order #{self.id} - {self.customer_name}"

    @property
    def customer_name(self):
        """Who placed the order, for a surface that labels a row: the account's
        username, else the guest's email (the only identity a guest carries)."""
        if self.user_id is None:
            return self.guest_email
        return self.user.username

    @property
    def recipient(self):
        """Where order mail for this row goes: the account's email, else the
        guest email captured at checkout, so the order.paid notification never
        raises on a NULL ``user``."""
        if self.user_id is None:
            return self.guest_email
        return self.user.email

    def stamp_fulfilment_event(self, status, *, now=None):
        """Stamp the business-event columns a fulfilment move completes.

        ``shipped`` is the moment the order leaves the store, so it stamps
        both ``shipped_at`` (the dispatch event) and ``fulfilled_at`` (the
        order is now fulfilled); ``delivered`` stamps ``delivered_at``.
        Each column is written once: a set event time is never mutated, so
        replaying a transition or re-saving an already-shipped order keeps
        the original instant. Returns the field names that were stamped, so
        an ``update_fields`` writer can persist exactly the new values.

        This is the writer the return window relies on: the window is
        anchored on ``delivered_at``, which stays NULL until the delivery
        transition really happens.
        """
        field_names = {
            "shipped": ("shipped_at", "fulfilled_at"),
            "delivered": ("delivered_at",),
        }.get(status, ())
        if not field_names:
            return []
        stamped_at = now or timezone.now()
        stamped = []
        for field_name in field_names:
            if getattr(self, field_name) is None:
                setattr(self, field_name, stamped_at)
                stamped.append(field_name)
        return stamped

    def _preserve_committed_timestamps(self, update_fields):
        """Restore event stamps a stale instance would otherwise erase.

        Writers load an Order, another writer commits the event (stamping
        its column), then the stale instance saves: its loaded NULL would
        overwrite the committed stamp and the return window would lose the
        delivery instant. When this save writes a timestamp column (a full
        save, or the column is in ``update_fields``), a committed non-NULL
        value wins over the instance's NULL. Columns this save does not
        write are left alone entirely.
        """
        if update_fields is not None and not any(
            field_name in update_fields for field_name in ORDER_EVENT_TIMESTAMP_FIELDS
        ):
            return
        row = (
            type(self)
            ._default_manager.filter(pk=self.pk)
            .values_list(*ORDER_EVENT_TIMESTAMP_FIELDS)
            .first()
        )
        if row is None:
            return
        for field_name, committed in zip(
            ORDER_EVENT_TIMESTAMP_FIELDS, row, strict=True
        ):
            if getattr(self, field_name) is not None:
                continue
            if committed is not None:
                setattr(self, field_name, committed)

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

    def _mutated_excluded_fields(self):
        baseline = self.__dict__.get("_loaded_excluded_values", {})
        mutated = []
        for name in ORDER_FULL_SAVE_EXCLUDED_FIELDS:
            if name not in self.__dict__:
                continue  # still deferred, hence untouched
            current = self.__dict__[name]
            if name not in baseline:
                mutated.append(name)  # value assigned where none was loaded
            elif current is baseline[name]:
                continue
            elif isinstance(current, Expression) or current != baseline[name]:
                mutated.append(name)
        return mutated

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
            written = tuple(
                name
                for name in ORDER_FULL_SAVE_EXCLUDED_FIELDS
                if name in self.__dict__
                and (
                    name not in baseline
                    or (
                        self.__dict__[name] is not baseline[name]
                        and (
                            isinstance(self.__dict__[name], Expression)
                            or self.__dict__[name] != baseline[name]
                        )
                    )
                )
            )
        for name in written:
            if name in self.__dict__:
                baseline[name] = self.__dict__[name]
            else:
                baseline.pop(name, None)

    def save(self, *args, **kwargs):
        """Stamp fulfilment events on the transition that performs them.

        The delivery writers are many (admin change form, bulk action, the
        fulfil API and the shipment lifecycle), so the timestamp writer lives
        here: any real status change to ``shipped`` or ``delivered`` stamps
        the event columns before the row is written. ``update_fields`` writers
        get the stamped columns appended, so the event time cannot be lost.
        A create, a self-save and a queryset ``update`` write no event; a
        legacy row whose status changes through a non-status save is not
        retroactively stamped. ``stamp_fulfilment_event`` keeps every stamp
        immutable once set, and ``_preserve_committed_timestamps`` stops a
        stale instance from erasing a stamp another writer committed.
        """
        update_fields = kwargs.get("update_fields")
        adding = self._state.adding
        if self.pk is not None and not adding and update_fields is None:
            mutated = self._mutated_excluded_fields()
            if mutated:
                raise ValueError(
                    "Order full save() with mutated gateway-owned field(s) "
                    + ", ".join(mutated)
                    + " would silently discard them; use explicit "
                    "update_fields including the field(s) to persist them"
                )
        # Edge guard (#66 slice): only a column this save actually writes is
        # checked; create/self-transition pass. Preconditions run here too on
        # a real status change (writers keep their own pre-checks).
        # A full save strips payment_status below, so it counts as written
        # only when explicitly listed in update_fields; status and
        # fulfilment_status are written by a full save, so an absent
        # update_fields counts for them.
        _payment_written = (
            update_fields is not None and "payment_status" in update_fields
        )
        _status_written = update_fields is None or "status" in update_fields
        _fulfilment_written = (
            update_fields is None or "fulfilment_status" in update_fields
        )
        if (
            self.pk is not None
            and not adding
            and (_status_written or _payment_written or _fulfilment_written)
        ):
            stored_row = (
                type(self)
                ._default_manager.filter(pk=self.pk)
                .values_list(
                    "status",
                    "payment_status",
                    "payment_method",
                    "fulfilment_status",
                    "held_for_refund_at",
                )
                .first()
            )
            if stored_row is not None:
                (
                    stored_status,
                    stored_payment,
                    stored_method,
                    stored_fulfilment,
                    stored_held_for_refund_at,
                ) = stored_row
                # F3: a confirmed but still-unpaid COD order (cod_pending)
                # cancels pre-dispatch; the status table alone cannot say
                # so, and the refund seam refuses COD outright.
                cod_unpaid_cancel = (
                    stored_status == "confirmed"
                    and self.status == "cancelled"
                    and stored_payment == "cod_pending"
                    and stored_method == PAYMENT_METHOD_COD
                )
                if (
                    _status_written
                    and not cod_unpaid_cancel
                    and not transition_allowed(stored_status, self.status)
                ):
                    raise ValueError(
                        f"Order #{self.pk} cannot move status from "
                        f"'{stored_status}' to '{self.status}'."
                    )
                if _payment_written and not payment_transition_allowed(
                    stored_payment, self.payment_status
                ):
                    raise ValueError(
                        f"Order #{self.pk} cannot move payment_status from "
                        f"'{stored_payment}' to '{self.payment_status}'."
                    )
                if _fulfilment_written and not fulfilment_transition_allowed(
                    stored_fulfilment, self.fulfilment_status
                ):
                    raise ValueError(
                        f"Order #{self.pk} cannot move fulfilment_status from "
                        f"'{stored_fulfilment}' to '{self.fulfilment_status}'."
                    )
                # The EFFECTIVE proposed tuple: a written column reads from
                # memory, an unwritten one from the stored row (a full save
                # strips payment_status, so it counts only when listed).
                effective_status = self.status if _status_written else stored_status
                effective_payment = (
                    self.payment_status if _payment_written else stored_payment
                )
                effective_fulfilment = (
                    self.fulfilment_status if _fulfilment_written else stored_fulfilment
                )
                # Preconditions run only on a real status change, against the
                # PROPOSED row: a capture that confirms in the same save is
                # judged as confirmed, never as the held pending shape it is
                # leaving. Writers pre-check and keep their own envelopes;
                # this is the backstop for saves that bypass them.
                if effective_status != stored_status:
                    proposed = copy.copy(self)
                    proposed.status = effective_status
                    proposed.payment_status = effective_payment
                    proposed.fulfilment_status = effective_fulfilment
                    # payment_method is not lifecycle, but the COD branch of
                    # the shipped checks reads it: trust memory only when the
                    # save writes it, else the stored row.
                    if update_fields is None or "payment_method" in update_fields:
                        proposed.payment_method = self.payment_method
                    else:
                        proposed.payment_method = stored_method
                    failures = precondition_failures(proposed, effective_status)
                    if failures:
                        raise ValueError(
                            f"Order #{self.pk} cannot move status to "
                            f"'{effective_status}': " + "; ".join(failures) + "."
                        )
                # Joint guard on the effective tuple, and only when this save
                # CHANGES it: an unrelated edit of a legacy row already sitting
                # in a forbidden combo must keep saving (no new false
                # rejections), while every move INTO one is refused.
                if (
                    effective_status,
                    effective_payment,
                    effective_fulfilment,
                ) != (stored_status, stored_payment, stored_fulfilment):
                    # The held-capture exemption is the bind's OWN save: it
                    # NEWLY sets the held marker while recording the capture
                    # (payment_status -> captured). A marker an earlier save
                    # left behind must never arm a later capture, even when
                    # re-listed in update_fields.
                    late_held_capture = (
                        self.held_for_refund_at is not None
                        and stored_held_for_refund_at is None
                        and update_fields is not None
                        and "payment_status" in update_fields
                        and "held_for_refund_at" in update_fields
                        and self.payment_status == PAYMENT_CAPTURED
                        and stored_payment not in CAPTURED_MONEY_PAYMENT_STATUSES
                    )
                    joint_failures = joint_guard_failures(
                        effective_status,
                        effective_payment,
                        effective_fulfilment,
                        stored=(stored_status, stored_payment, stored_fulfilment),
                        held_for_refund=late_held_capture,
                    )
                    if joint_failures:
                        raise ValueError(
                            f"Order #{self.pk} cannot be "
                            f"'{effective_status}': " + "; ".join(joint_failures) + "."
                        )
        status_is_written = update_fields is None or "status" in update_fields
        if self.pk is not None and status_is_written:
            previous_status = (
                type(self)
                ._default_manager.filter(pk=self.pk)
                .values_list("status", flat=True)
                .first()
            )
            if previous_status is not None and previous_status != self.status:
                stamped = self.stamp_fulfilment_event(self.status)
                if stamped and update_fields is not None:
                    kwargs["update_fields"] = set(update_fields) | set(stamped)
        if self.pk is not None:
            self._preserve_committed_timestamps(kwargs.get("update_fields"))
            # A full save must not resurrect a superseded guest token: the
            # claim rotation (#82) writes via queryset update, so a stale
            # instance (the admin form loaded before the claim) carrying
            # the pre-rotation token would otherwise revive the revoked
            # credential and kill its replacement. Explicit
            # update_fields=["guest_token"] writes stay deliberate.
            if update_fields is None:
                committed_token = (
                    type(self)
                    ._default_manager.filter(pk=self.pk)
                    .values_list("guest_token", flat=True)
                    .first()
                )
                if committed_token != self.guest_token:
                    self.guest_token = committed_token
                # task: PR178-delta4 -- mutated excluded fields raised above;
                # unmutated (stale/deferred) ones are stripped here.
                if not self._state.adding:
                    kwargs["update_fields"] = [
                        field.name
                        for field in self._meta.concrete_fields
                        if not field.primary_key
                        and field.name not in ORDER_FULL_SAVE_EXCLUDED_FIELDS
                    ]
        result = super().save(*args, **kwargs)
        self._rebaseline_excluded_after_save(adding, update_fields)
        return result

    def has_queued_capture(self):
        """A capture webhook recorded but not yet applied (#166)."""
        if self.pk is None:
            return False
        linked = self.payment_events.filter(
            event_type=WEBHOOK_EVENT_CAPTURED,
            outcome=PaymentEvent.Outcome.RECORDED,
        )
        # Or one that arrived before the bind, unlinked until the healer applies it.
        # The bind is read from the row, column to column (SQLite cannot bind a
        # value to a KT lookup).
        unpaid = Order.objects.filter(
            pk=self.pk,
            payment_status__in=STRANDED_PAYMENT_STATUSES,
            razorpay_order_id=OuterRef("claimed_order_id"),
        )
        waiting = PaymentEvent.waiting_captures().filter(Exists(unpaid))
        return linked.exists() or waiting.exists()

    @property
    def refundable_remaining(self):
        """Money still refundable against this order's captured payment.

        The ceiling is ``total_amount``: no Payment model exists in this
        schema, so an order's captured amount IS its total, and the refund
        writer only ever runs once ``payment_status`` says the payment was
        captured. Two deductions, and they are the whole refund vocabulary:

        * ``refunded_total`` - PROCESSED rows, money the provider moved;
        * ``reserved_total`` - active PENDING reservations, money an
          in-flight (or crashed, unexpired) gateway call has already
          promised, which must not be promised a second time.

        A FAILED row deducts nothing (the provider did not move money and
        its reservation is released), and a PENDING row past
        ``reserved_until`` deducts nothing either (the reservation lapsed;
        the row remains forensic). Quantized on both sides, so the balance
        is a 2-dp money Decimal and never a carry-over of extra decimal
        places (conventions.md money rule, same as every other amount in
        this file).
        """
        return (
            quantize_money(self.total_amount)
            - Refund.refunded_total(self)
            - Refund.reserved_total(self)
        )


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")

    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True)

    # task: T-20261120-003 — nullable for historical lines during the
    # additive train; PROTECT so a sale's line can never lose its variant and
    # silently fall back to the product snapshot.
    variant = models.ForeignKey(
        ProductVariant,
        on_delete=models.PROTECT,
        related_name="order_items",
        null=True,
        blank=True,
    )

    product_name = models.CharField(max_length=200, default="")

    # Frozen identity snapshots, set once at checkout and never updated. No
    # variant-selection input exists yet, so ``sku`` snapshots empty and
    # ``variant_name`` mirrors the product name until a matched variant fills
    # both.
    sku = models.CharField(
        max_length=64,  # ProductVariant.sku width, so a later variant-matched
        default="",  # population source fits without another migration
    )

    variant_name = models.CharField(
        max_length=200,  # product_name width: it mirrors the product name
        default="",
    )

    price = models.DecimalField(max_digits=10, decimal_places=2)

    quantity = models.PositiveIntegerField()

    subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    # This line's total across its OrderTaxLine rows.
    tax_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        db_default=Decimal("0.00"),
    )

    # Denomination of price/subtotal, set once beside the amounts it labels.
    currency = models.CharField(
        max_length=3,  # ISO 4217 code width
        default=default_currency,
    )

    def __str__(self):
        return f"{self.product_name} x {self.quantity}"


# The machine stays dependency-free, so the ORM-backed precondition callables
# live here and register into its extension hook at import; each returns a list
# of failure reasons (empty = met).


def _sale_committed(order):
    """Whether a sale was ever committed for ``order``: a CONVERTED hold or a
    SALE stock movement whose order FK is this order. Either is the ledger
    evidence the capture writers leave; a RELEASED hold with no SALE movement
    is a refused sale, not a sold order. The movement note is display only
    and is never read as evidence (#66 slice)."""
    if order.stock_reservations.filter(
        status=StockReservation.Status.CONVERTED
    ).exists():
        return True
    if not order.pk:
        return False
    return StockMovement.objects.filter(
        reason=StockMovement.Reason.SALE, order=order
    ).exists()


def _is_held_for_refund(order):
    # PR162-delta1: pending+captured-money is held by construction (sale
    # writers confirm atomically); past pending, the retained
    # held_for_refund_at stamp is the evidence. Audit detail is display
    # only and is never read here (#66 slice).
    if order.payment_status not in CAPTURED_MONEY_PAYMENT_STATUSES:
        return False
    if order.status == "pending":
        return True
    return order.held_for_refund_at is not None


def _require_not_held_for_refund(order):
    """PR162-delta1: fulfilment starts pending->confirmed, so the held gate
    must refuse there too, not only at shipped (by then the row is confirmed).

    #86/#193 auto-refund: a fully refunded hold leaves the captured-money
    statuses, so `_is_held_for_refund` stops seeing it; the retained held
    stamp plus no-sale evidence still refuses confirmation. Cancellation
    guards keep using `_is_held_for_refund` unchanged.
    """
    if _is_held_for_refund(order):
        return ["payment is held for refund and cannot be fulfilled"]
    if order.held_for_refund_at is not None and not _sale_committed(order):
        return ["payment is held for refund and cannot be fulfilled"]
    return []


def _require_captured_payment(order):
    """Ship only after the money is real: a shipped order whose payment later
    fails is un-reconcilable.

    ``partially_refunded`` is real money too (the Refund row is what
    reconciliation reads) so the remainder may ship; refusing it would strand
    paid-for inventory with no operator route out. COD is paid at/after
    delivery, so it waives the capture and ships on the items check alone.

    A HELD capture (#158) also reads as captured money - captured dimension,
    bound gateway id, ``paid_at`` - but no sale was committed, so the money
    is refund-only: shipping would send goods for a charge that must be
    returned. Rows real capture writers sold carry a SALE movement or a
    CONVERTED hold; legacy captured rows without the bound-id/``paid_at``
    stamp are not the held shape and keep shipping as before.

    F3 replaced the blanket COD waiver: a COD order ships only from the
    honest money state ``cod_pending`` (cash promised, not yet collected),
    so a mislabelled pending/cod_collected/cod_refused COD row fails here
    with a named reason instead of shipping on the method label alone."""
    if order.payment_method == PAYMENT_METHOD_COD:
        if order.payment_status != "cod_pending":
            return [
                f"cod payment must be cod_pending to ship (is '{order.payment_status}')"
            ]
        return []
    if order.payment_status not in CAPTURED_MONEY_PAYMENT_STATUSES:
        return [f"payment must be captured (is '{order.payment_status}')"]
    # PR172-merge (#158/#162): held-stamp gate first (cheap, contextual for
    # pending), then evidence gate for stamp-less confirmed held rows.
    if _is_held_for_refund(order):
        return ["payment is held for refund and cannot ship"]
    if (
        order.razorpay_payment_id
        and order.paid_at is not None
        and not _sale_committed(order)
    ):
        return [
            "payment is held for refund: captured but no sale committed for this order"
        ]
    return []


def _require_items_to_ship(order):
    """The order must have fulfilment-ready items - no lines, nothing to ship."""
    if not order.items.exists():
        return ["order has no items to ship"]
    return []


def _require_no_queued_capture(order):
    """A recorded-but-unapplied capture is charged money with no refund path
    yet; cancelling now would strand it (#166). The cancel writers answer 409
    first - this is the save-level backstop for saves that bypass them."""
    if order.has_queued_capture():
        return [
            "a captured payment is queued against this order and has not "
            "been applied yet"
        ]
    return []


register_transition_preconditions("confirmed", _require_not_held_for_refund)
register_transition_preconditions(
    "shipped", _require_captured_payment, _require_items_to_ship
)
register_transition_preconditions("cancelled", _require_no_queued_capture)


class OrderStatusEvent(models.Model):
    """One immutable row per status transition.

    Every transition appends exactly one row in the same transaction
    (rollback-together); the save guard rejects any re-save and the admin is
    view-only, so no code path rewrites history. ``actor`` is SET_NULL so
    deleting a user never cascades into the audit trail, and ``from_status`` is
    NULL only for creation events. This is the transition trail; the
    privileged-action LogEntry trail complements it, never replaces it.
    """

    order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="status_events"
    )

    from_status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        null=True,
        blank=True,
    )

    to_status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
    )

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="order_status_events",
    )

    trigger = models.CharField(
        max_length=30,
        choices=STATUS_EVENT_TRIGGERS,
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Newest first; the id breaks ties between events written in the same
        # transaction with equal timestamps.
        ordering = ("-created_at", "-id")
        verbose_name = "order status event"
        verbose_name_plural = "order status events"

    def save(self, *args, **kwargs):
        # Append-only: a pk means an update path that would rewrite history.
        if self.pk is not None:
            raise TypeError("OrderStatusEvent rows are append-only")
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.order_id}: {self.from_status}->{self.to_status} ({self.trigger})"


class OrderTaxLineQuerySet(models.QuerySet):
    """Refuses the bulk writes that bypass ``save()``: the rows are append-only."""

    def update(self, **kwargs):
        raise TypeError("OrderTaxLine rows are append-only")

    def bulk_create(self, objs, *args, **kwargs):
        # update_conflicts turns an insert into an UPDATE; refuse it positionally
        # too (batch_size, ignore_conflicts, update_conflicts, update_fields,
        # unique_fields).
        positional_conflict = (
            (len(args) >= 3 and args[2])
            or (len(args) >= 4 and args[3])
            or (len(args) >= 5 and args[4])
        )
        if (
            positional_conflict
            or kwargs.get("update_conflicts")
            or kwargs.get("update_fields")
            or kwargs.get("unique_fields")
        ):
            raise TypeError("OrderTaxLine rows are append-only")
        return super().bulk_create(objs, *args, **kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        raise TypeError("OrderTaxLine rows are append-only")

    def delete(self):
        raise TypeError("OrderTaxLine rows are append-only")


class OrderTaxLine(models.Model):
    """One immutable tax component of an order, frozen at checkout.

    The authority for historical tax. NULL ``order_item`` is the shipping charge;
    ``rate`` is recorded even when nothing was charged.
    """

    objects = OrderTaxLineQuerySet.as_manager()

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="tax_lines")
    order_item = models.ForeignKey(
        OrderItem,
        on_delete=models.CASCADE,
        related_name="tax_lines",
        null=True,
        blank=True,
    )
    tax_kind = models.CharField(max_length=40)
    jurisdiction = models.CharField(max_length=40, blank=True, default="")
    rate = models.DecimalField(max_digits=6, decimal_places=3)
    taxable_base = models.DecimalField(max_digits=10, decimal_places=2)
    tax_amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default=default_currency)
    inclusive = models.BooleanField(default=True)
    reverse_charge = models.BooleanField(default=False)
    exemption_reason = models.CharField(max_length=200, blank=True, default="")
    tax_code = models.CharField(max_length=40, blank=True, default="")
    hsn_code = models.CharField(max_length=12, blank=True, default="")
    place_of_supply = models.CharField(max_length=64, blank=True, default="")
    customer_tax_id = models.CharField(max_length=64, blank=True, default="")
    policy_code = models.CharField(max_length=60)
    policy_version = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("id",)

    def save(self, *args, **kwargs):
        # Append-only: a pk means an update path that would rewrite history.
        if self.pk is not None:
            raise TypeError("OrderTaxLine rows are append-only")
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.order_id} {self.tax_kind} {self.tax_amount} ({self.policy_code})"


class Refund(models.Model):
    """[R-1.14] One refund attempt against an order's captured payment.

    Spec section 1 puts "Payment gateway, refunds, webhooks" in the payments
    row of the system overview, and the finance operator's job is to
    "reconcile payments, refunds and financial reports" ([1.31]) - which
    needs a row per refund: what was returned, why, who returned it and which
    refund the provider acknowledged.

    ``kind`` records the REQUEST, not the order's resulting state: a refund
    is FULL when it cleared the order's remaining balance (an omitted amount,
    or an explicit one equal to what was left) and PARTIAL when it left some
    money still refundable. The order's payment dimension is the derived
    answer to "what is left", never a field stored here.

    ``status`` is the reservation vocabulary, and it has exactly three
    values:

    * PENDING - a COMMITTED reservation. The row is written and committed
      before the gateway is called, so its amount reserves refundable
      balance while the provider call is in flight. A process that dies
      before settling leaves this value behind as forensic evidence; once
      ``reserved_until`` passes, the reservation stops reducing the balance
      and ``sweep_refund_reservations`` records the lapse as FAILED
      ``reservation_expired`` (the row is never deleted).
    * FAILED - no money moved. ``failure_code`` explains how the attempt
      failed; the reservation is released (its row deducts nothing) and the
      row remains as the attempt's trail.
    * PROCESSED - the provider acknowledged the refund; the money moved.

    ``failure_code`` explains a FAILED row (a definitive provider refusal or
    an expired reservation); it is NULL for rows that failed before the field
    existed and for rows that are not FAILED.

    ``reserved_until`` bounds a PENDING reservation. NULL means the
    reservation is held indefinitely (legacy or never-expire rows).
    ``reserved_total`` counts those conservatively; new reservations always
    set an expiry, and settling (FAILED/PROCESSED) clears it.

    ``gateway_attempted_at`` is durable evidence that a provider call may have
    been made for this row. It is committed BEFORE the call, so a process that
    dies after the request left cannot leave a PENDING row that reads as "no
    money moved": the sweep settles such a row FAILED ``reconcile_required``
    and admission stays blocked until ``reconcile_refund_attempts`` binds the
    provider's answer. NULL means no call was attempted for the current
    reservation.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PROCESSED = "processed", "Processed"
        FAILED = "failed", "Failed"

    class FailureCode(models.TextChoices):
        PROVIDER_REFUSED = "provider_refused", "Provider refused"
        RESERVATION_EXPIRED = "reservation_expired", "Reservation expired"
        # PR193-delta3: settle recheck found no local balance (provider moved).
        SETTLE_OVERDRAWN = "settle_overdrawn", "Settle overdrawn"
        # The gateway may have moved money but its answer was never applied:
        # admission stays blocked until reconciliation (or a late settle).
        RECONCILE_REQUIRED = "reconcile_required", "Reconcile required"
        # task: PR299-overreserve -- the reservation was resized to zero by a
        # refund booked afterwards; terminal, so no sweep re-issues it.
        SUPERSEDED = "superseded", "Superseded"
        # Closed by an operator as no money moved; terminal, never sent again.
        RELEASED = "released", "Released by an operator"

    class Kind(models.TextChoices):
        FULL = "full", "Full"
        PARTIAL = "partial", "Partial"

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="refunds")

    amount = models.DecimalField(max_digits=10, decimal_places=2)

    # The part of ``amount`` that is returned tax; set on PROCESSED.
    tax_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        db_default=Decimal("0.00"),
    )

    reason = models.TextField()

    kind = models.CharField(max_length=10, choices=Kind.choices)

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )

    # When a PENDING reservation stops reducing the order's refundable
    # balance. NULL means "held indefinitely": legacy rows, and the
    # conservative default for any row whose expiry was never recorded.
    # Cleared on the FAILED/PROCESSED transitions, so only active
    # reservations occupy this index.
    reserved_until = models.DateTimeField(null=True, blank=True)

    # task: PR193-delta2 -- exclusive worker claim token for execute_reserved_refund:
    # set by CAS (WHERE claim_token IS NULL) before the gateway call, cleared on
    # settle/refuse/ambiguous-release; NULL row = unclaimed, claimable.
    claim_token = models.CharField(max_length=64, null=True, blank=True)

    # Why a FAILED row failed. NULL for rows that failed before this field
    # existed (and for rows that are not FAILED), so an operator can tell a
    # definitive provider refusal from a swept expired reservation.
    failure_code = models.CharField(max_length=32, blank=True, null=True)

    # The provider's own refund reference, nullable only for the in-flight
    # PENDING write above and unique so one gateway refund can never be
    # recorded against two rows (the reconciliation join key).
    gateway_refund_id = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        unique=True,
    )

    # Durable evidence, committed before the provider call, that this row's
    # reservation may have moved money. A lapsed PENDING row carrying it is
    # swept to FAILED reconcile_required, never plain reservation_expired.
    gateway_attempted_at = models.DateTimeField(null=True, blank=True)

    # Set only by reconcile_refund_attempts after a complete provider listing
    # showed no refund this attempt could have created. It clears the
    # admission block for THIS row while keeping the FAILED trail; a new
    # gateway attempt for the row clears it again.
    reconciled_absent_at = models.DateTimeField(null=True, blank=True)

    # SET_NULL, like OrderStatusEvent.actor: deleting a staff account must
    # never cascade into the financial trail.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="order_refunds",
    )

    # The staff API key that issued it, whose daily limit it counts against.
    api_key = models.ForeignKey(
        "accounts.ApiKey",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="refunds",
        db_index=False,
    )

    # Replay identity scoped to the order: a retry after a timeout collapses
    # onto the refund already produced rather than paying twice. NULLs stay
    # distinct, so keyless attempts are unaffected.
    idempotency_key = models.CharField(
        max_length=128,
        null=True,
        blank=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "-id")
        verbose_name = "refund"
        verbose_name_plural = "refunds"
        constraints = [
            # The concurrency authority for a keyed retry: the writer probes
            # under the Order lock, and this is the last-resort guarantee one
            # order cannot hold two refunds for one key.
            models.UniqueConstraint(
                fields=["order", "idempotency_key"],
                name="orders_refund_order_idem_uidx",
            ),
        ]
        indexes = [
            # Serves the reservation-aware balance read. Named to fit
            # Django's 30-character cross-database cap (the ticket's
            # ``..._until_idx`` spelling is 32 and fails models.E034).
            models.Index(
                fields=["reserved_until"],
                name="orders_refund_reserved_until",
            ),
            models.Index(
                fields=["api_key", "updated_at"], name="orders_refund_api_key_idx"
            ),
        ]

    @classmethod
    def refunded_total(cls, order):
        """Money already refunded against ``order``, quantized to 2 dp.

        Only PROCESSED rows count: the provider acknowledged those refunds,
        so this is exactly the money that moved. PENDING is a reservation,
        not money moved, and is accounted for separately by
        :meth:`reserved_total`; FAILED deducts nothing because its
        reservation was released and no money moved.
        """
        total = cls.objects.filter(
            order=order,
            status=cls.Status.PROCESSED,
        ).aggregate(total=Sum("amount"))["total"]
        return quantize_money(total if total is not None else Decimal("0.00"))

    @classmethod
    def reserved_total(cls, order):
        """Money held by active PENDING reservations against ``order``.

        A reservation counts while it has no expiry (NULL = held
        indefinitely, the conservative legacy default) or while its expiry
        is still in the future. A lapsed PENDING row stops reducing the
        balance and is settled FAILED by
        ``sweep_refund_reservations``; it is never deleted, so it remains
        as forensic evidence while its promise no longer competes for the
        order's money.
        """
        now = timezone.now()
        total = (
            cls.objects.filter(
                order=order,
                status=cls.Status.PENDING,
            )
            .filter(Q(reserved_until__isnull=True) | Q(reserved_until__gt=now))
            .aggregate(total=Sum("amount"))["total"]
        )
        return quantize_money(total if total is not None else Decimal("0.00"))

    @classmethod
    def unresolved_attempts(cls, order, *, now=None, exclude_pk=None):
        """Rows whose gateway outcome may have moved money, still unresolved.

        Two shapes block a new reservation: a FAILED ``reconcile_required``
        row, and a PENDING row that carries attempt evidence but whose
        reservation has lapsed (the sweep has not recorded it yet). A row
        whose absence was verified at the provider is resolved and blocks
        nothing. The Order row lock is the caller's concurrency authority, as
        it is for the balance gate.
        """
        now = now or timezone.now()
        rows = cls.objects.filter(order=order, reconciled_absent_at__isnull=True)
        if exclude_pk is not None:
            rows = rows.exclude(pk=exclude_pk)
        return rows.filter(
            Q(
                status=cls.Status.FAILED,
                failure_code=cls.FailureCode.RECONCILE_REQUIRED,
            )
            | (
                Q(status=cls.Status.PENDING, gateway_attempted_at__isnull=False)
                & (Q(reserved_until__isnull=True) | Q(reserved_until__lte=now))
            )
        )

    def __str__(self):
        return f"Refund #{self.pk} {self.amount} ({self.kind})"

    def save(self, *args, **kwargs):
        # Instance-write guard mirroring ReturnRequest.save(): create and
        # self-transitions pass; legal writers use transition_refund.
        update_fields = kwargs.get("update_fields")
        if (
            self.pk is not None
            and not self._state.adding
            and (update_fields is None or "status" in update_fields)
        ):
            stored = (
                type(self)
                ._default_manager.filter(pk=self.pk)
                .values_list("status", flat=True)
                .first()
            )
            if (
                stored is not None
                and self.status != stored
                and self.status not in REFUND_ALLOWED_TRANSITIONS.get(stored, set())
            ):
                raise ValueError(
                    f"Refund #{self.pk} cannot move from '{stored}' to "
                    f"'{self.status}'. Allowed from '{stored}': "
                    f"{', '.join(sorted(REFUND_ALLOWED_TRANSITIONS.get(stored, set()))) or 'nothing'}."
                )
        return super().save(*args, **kwargs)


# The refund FSM table (asserted by orders.refunds.transition_refund and
# by Refund.save above); lives beside the model like RETURN_ALLOWED_TRANSITIONS.
REFUND_ALLOWED_TRANSITIONS = {
    Refund.Status.PENDING: {Refund.Status.PROCESSED, Refund.Status.FAILED},
    Refund.Status.FAILED: {Refund.Status.PENDING},
    Refund.Status.PROCESSED: set(),
}


# ==================================
# [SPEC-E-01] the customer refund-request lifecycle
# ==================================
#
# A customer request is a different lifecycle from ``Refund`` above, and it is
# deliberately a separate table rather than a new status on that one. A
# ``Refund`` PENDING row is the first phase of the two-phase writer: a
# reservation committed before the gateway call, which then runs outside any
# transaction before settlement in its own atomic block. A customer request
# pending means "the customer asked and a staff member has not decided yet".
# Loading both meanings onto one row would make the refund writer's
# concurrency authority ambiguous and would let a request masquerade as money
# already moving. Approval is E-02, which is the only seam allowed to call the
# gateway and write a ``Refund``.


class RefundRequestStatus(models.TextChoices):
    """The decision vocabulary for a customer's refund request.

    Module level so the partial unique index below can be built before the
    model class exists; the model aliases it as ``RefundRequest.Status``.
    """

    PENDING = "pending", "Pending"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"


REFUND_REQUEST_STATUS_CHOICES = RefundRequestStatus.choices


class RefundRequest(models.Model):
    """One customer's request for a refund on an order.

    The row is the ASK, never the money: filing one writes no ``Refund`` and
    moves no ``payment_status``. ``requester`` and ``decided_by`` are SET_NULL
    so deleting an account cannot erase the financial trail, and ``items``
    holds order-item ids (empty = the whole order), validated at the view.
    """

    Status = RefundRequestStatus

    order = models.ForeignKey(
        Order,
        # CASCADE: a request is a record OF one order, with no referent once
        # that order is gone.
        on_delete=models.CASCADE,
        related_name="refund_requests",
    )

    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # SET_NULL, never CASCADE: deleting an account must not cascade into
        # the financial trail.
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="refund_requests",
    )

    reason = models.TextField()

    # JSON list of order-item ids; empty = the whole order. No per-element DB
    # constraint is possible on SQLite, so the view validates every id.
    items = models.JSONField(default=list, blank=True)

    status = models.CharField(
        max_length=20,
        choices=REFUND_REQUEST_STATUS_CHOICES,
        default=RefundRequestStatus.PENDING,
    )

    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="decided_refund_requests",
    )

    decided_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")
        verbose_name = "refund request"
        verbose_name_plural = "refund requests"
        constraints = [
            # One pending request per order: the view probes under the Order
            # lock, and this partial index is the last-resort guarantee. Scoped
            # to ``pending`` so a decided request releases the order.
            models.UniqueConstraint(
                fields=["order"],
                condition=Q(status=RefundRequestStatus.PENDING),
                name="orders_refundrequest_pending_uidx",
            ),
        ]

    def __str__(self):
        return f"Refund request #{self.pk} ({self.status})"


# The return has its OWN lifecycle dimension (requested, approved, rejected,
# received, inspected, closed), deliberately not wired into orders.state: that
# module is audited and holds the order status and payment dimensions only.


class ReturnStatus(models.TextChoices):
    """The return dimension's vocabulary, as a choices enum.

    Module level because the machine table and the partial unique index are
    built from these values before the model class exists; the model aliases it
    as ``ReturnRequest.Status``.
    """

    REQUESTED = "requested", "Requested"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"
    RECEIVED = "received", "Received"
    INSPECTED = "inspected", "Inspected"
    CLOSED = "closed", "Closed"


RETURN_STATUS_CHOICES = ReturnStatus.choices

# The legal edges: ``requested`` is the only branching point, and "rejected" is
# a decision rather than a stage - a rejected request never becomes a return
# that arrived.
RETURN_ALLOWED_TRANSITIONS = {
    ReturnStatus.REQUESTED: {ReturnStatus.APPROVED, ReturnStatus.REJECTED},
    ReturnStatus.APPROVED: {ReturnStatus.RECEIVED},
    ReturnStatus.RECEIVED: {ReturnStatus.INSPECTED},
    ReturnStatus.INSPECTED: {ReturnStatus.CLOSED},
    ReturnStatus.REJECTED: set(),
    ReturnStatus.CLOSED: set(),
}


def return_transition_allowed(old_status, new_status):
    """Whether a return request may move from ``old_status`` to ``new_status``.

    Mirrors ``orders.state.transition_allowed``, including its self-transition
    replay rule; separate so the audited order machine cannot acquire a
    return's vocabulary.
    """
    return new_status == old_status or new_status in RETURN_ALLOWED_TRANSITIONS.get(
        old_status, set()
    )


# A customer may hold only ONE of these per order, enforced by the partial
# unique constraint below; a closed or rejected request releases the order.
RETURN_OPEN_STATUSES = (
    ReturnStatus.REQUESTED,
    ReturnStatus.APPROVED,
    ReturnStatus.RECEIVED,
    ReturnStatus.INSPECTED,
)


def _allowed_from(status):
    """The statuses ``status`` may move to, as one human-readable clause.

    One formatter for both refusal messages (the save guard and the admin
    form), so the operator is never told two different things. ``"nothing"``
    rather than an empty string for a terminal status.
    """
    allowed = ", ".join(sorted(RETURN_ALLOWED_TRANSITIONS.get(status, set())))
    return allowed or "nothing"


def _reject_oversized_value(model, field_name, value):
    """Raise when ``value`` is a string wider than the column it is written to.

    A per-app copy of ``shipping.models._reject_oversized``: SQLite does not
    enforce a ``varchar(n)`` width while Postgres raises ``DataError``, so an
    over-length save would pass the suite and 500 in production. The bound is
    read off the field so it cannot drift from the schema; only ``str`` is
    measured.
    """
    max_length = getattr(model._meta.get_field(field_name), "max_length", None)
    if max_length is None or not isinstance(value, str):
        return
    if len(value) > max_length:
        raise ValueError(
            f"{model.__name__}.{field_name} must be at most {max_length} characters"
        )


def _reject_oversized_return_values(instance):
    """Apply :func:`_reject_oversized_value` to every bounded column.

    Called from ``ReturnRequest.save``, the write boundary the admin form
    funnels into; the queryset paths that bypass ``save`` are covered by the
    same helper in ``ReturnRequestQuerySet``.
    """
    for field in type(instance)._meta.concrete_fields:
        if not isinstance(field, models.CharField):
            continue
        _reject_oversized_value(
            type(instance), field.name, getattr(instance, field.attname)
        )


class ReturnRequestQuerySet(models.QuerySet):
    """A ``ReturnRequest`` queryset that will not move a status behind the machine.

    ``update()`` and ``bulk_update()`` never reach the admin's checked writer,
    so both are refused; the width gate rides those two paths but NOT
    ``bulk_create()``, an ORM-only gap documented rather than gated.
    """

    def update(self, **kwargs):
        if "status" in kwargs:
            raise ValueError(
                "ReturnRequest.status is moved only through the admin change "
                "form, which checks the return machine first; a bulk update "
                "cannot."
            )
        for stamp in ("delivered_at", "received_at"):
            if stamp in kwargs:
                raise ValueError(
                    f"ReturnRequest.{stamp} is immutable once set and is "
                    "stamped only by the return lifecycle; a bulk update "
                    "cannot write it."
                )
        # The width gate rides here too: a bulk update writes straight to the
        # column.
        for field_name, value in kwargs.items():
            _reject_oversized_value(ReturnRequest, field_name, value)
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        """Refuse a status move here too, and width-gate the rest.

        Also refused here (not just in ``update``) because the internal route is
        a Django implementation detail, and Django wraps the operation in
        ``transaction.atomic(savepoint=False)``, so raising before the block
        opens keeps the refusal recoverable.
        """
        fields = list(fields)
        if "status" in fields:
            raise ValueError(
                "ReturnRequest.status is moved only through the admin change "
                "form, which checks the return machine first; a bulk update "
                "cannot."
            )
        for stamp in ("delivered_at", "received_at"):
            if stamp in fields:
                raise ValueError(
                    f"ReturnRequest.{stamp} is immutable once set and is "
                    "stamped only by the return lifecycle; a bulk update "
                    "cannot write it."
                )
        for obj in objs:
            for field_name in fields:
                _reject_oversized_value(
                    ReturnRequest, field_name, getattr(obj, field_name)
                )
        return super().bulk_update(objs, fields, batch_size=batch_size)


class ReturnRequest(models.Model):
    """One customer's request to send an order back.

    The ASK moves no money: it creates no ``Refund``, changes no
    ``payment_status`` and touches no ``total_amount``. Approval is a
    staff decision and the one move that issues a refund through
    :mod:`orders.refunds` (see :mod:`orders.returns`); the request itself
    never does. Ownership is read off the order rather than stored twice,
    and guest requests are deliberately not offered (the spec routes
    returns under the account section).
    """

    class ReasonCode(models.TextChoices):
        # A code from a bounded vocabulary, not free text: codes are what staff
        # filter and report on; ``reason_note`` carries the customer's words.
        DAMAGED = "damaged", "Damaged in transit"
        DEFECTIVE = "defective", "Defective product"
        WRONG_ITEM = "wrong_item", "Wrong item received"
        NOT_AS_DESCRIBED = "not_as_described", "Not as described"
        CHANGED_MIND = "changed_mind", "Changed mind"

    # The module-level vocabulary, aliased so callers reach it the same way as
    # ``Shipment.Status`` and ``Refund.Status``.
    Status = ReturnStatus

    order = models.ForeignKey(
        Order,
        # CASCADE: a return request is a record OF one order, with no referent
        # once that order is gone.
        on_delete=models.CASCADE,
        related_name="return_requests",
    )

    # The refund the approval issued through the refund seam, once one has
    # been issued. NULL while the request is unapproved, and for an order
    # whose money never reached the gateway (COD / uncaptured). SET_NULL so
    # removing a refund row cannot erase the return's own history.
    refund = models.ForeignKey(
        Refund,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="return_requests",
    )

    status = models.CharField(
        # Width is enforced at every write boundary below because SQLite
        # would not.
        max_length=20,
        choices=RETURN_STATUS_CHOICES,
        default="requested",
    )

    reason_code = models.CharField(
        max_length=30,
        choices=ReasonCode.choices,
    )

    # TextField: the customer's own words have no honest bound, so there is no
    # width to enforce (the same reason ``Order.address`` is unbounded).
    reason_note = models.TextField(
        blank=True,
        default="",
    )

    # The two return stamps. There is no return status-event trail to derive
    # them from (only created_at/updated_at exist), so they are columns:
    # ``delivered_at`` snapshots the ORDER's delivered_at at filing (the
    # delivery instant the return window anchors on; NULL when the goods
    # never arrived) and ``received_at`` is stamped by the ->received
    # transition hook in orders.returns. Distinct events, distinct stamps:
    # the warehouse receipt must never be read as the customer's delivery,
    # or vice versa. Each is written once and immutable afterwards (the
    # save guard below, and the queryset refuses both outright).
    delivered_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "-id")
        verbose_name = "return request"
        verbose_name_plural = "return requests"
        constraints = [
            # One live request per order: the writer probes under the Order
            # lock, and this partial index makes the second INSERT raise
            # IntegrityError. Scoped to open statuses so a closed request
            # releases the order.
            models.UniqueConstraint(
                fields=["order"],
                condition=Q(status__in=RETURN_OPEN_STATUSES),
                name="orders_returnrequest_open_uidx",
            ),
        ]

    objects = ReturnRequestQuerySet.as_manager()

    def save(self, *args, **kwargs):
        """Refuse a width violation and an illegal status edge, then write.

        The width guard catches direct ORM writes SQLite would accept and
        Postgres would reject; the edge guard makes "no illegal transition" a
        property of the model. Neither is a lock - the admin form's
        ``select_for_update()`` is the critical section and this is the
        backstop; bulk paths that never reach ``save`` are refused in
        ``ReturnRequestQuerySet``.
        """
        _reject_oversized_return_values(self)
        if self._state.adding:
            # PR182-delta1: stamps are lifecycle-written; a stamp carried by
            # an unsaved row is a forgery, not the filing snapshot.
            for stamp in ("delivered_at", "received_at"):
                if getattr(self, stamp) is not None:
                    raise ValueError(
                        f"ReturnRequest.{stamp} is stamped only by the return "
                        "lifecycle; refusing to set it on creation."
                    )
        if self.pk is None and self.delivered_at is None and self.order_id is not None:
            # Snapshot the order's delivery instant at filing. Only ever
            # fills a NULL at creation, so a later order delivery cannot
            # rewrite a return already filed against undelivered goods.
            delivered = (
                type(self.order)
                ._default_manager.filter(pk=self.order_id)
                .values_list("delivered_at", flat=True)
                .first()
            )
            if delivered is not None:
                self.delivered_at = delivered
        if self.pk is not None:
            stored_row = (
                type(self)
                ._default_manager.filter(pk=self.pk)
                .values_list("status", "delivered_at", "received_at")
                .first()
            )
            if stored_row is not None:
                stored, stored_delivered, stored_received = stored_row
                for stamp, committed in (
                    ("delivered_at", stored_delivered),
                    ("received_at", stored_received),
                ):
                    if committed is not None and getattr(self, stamp) != committed:
                        raise ValueError(
                            f"ReturnRequest.{stamp} is immutable once set "
                            f"({committed!r}); refusing to rewrite it."
                        )
                if not return_transition_allowed(stored, self.status):
                    raise ValueError(
                        f"ReturnRequest #{self.pk} cannot move from '{stored}' to "
                        f"'{self.status}'. Allowed from '{stored}': "
                        f"{_allowed_from(stored)}."
                    )
        return super().save(*args, **kwargs)

    @property
    def is_open(self):
        """Whether this request is still being worked (see RETURN_OPEN_STATUSES)."""
        return self.status in RETURN_OPEN_STATUSES

    def __str__(self):
        # No `order` traversal: this renders per row in the admin grid, the CSV
        # export and LogEntry.
        return f"Return request #{self.pk} ({self.status})"


def _validate_return_line(line):
    """The quantity invariants for one return line, as write-time guards.

    The line's item must belong to the return's order, the quantity must be
    positive, and the cumulative quantity returned for that item across
    every non-rejected return of the order (a rejected request returned
    nothing) must not exceed what was ordered. The API seam validates
    first and answers 400; this guard is the backstop for direct ORM
    writes, mirroring ``ReturnRequest.save``.
    """

    def refuse(message):
        raise ValueError(message)

    if not line.quantity_returned or line.quantity_returned < 1:
        refuse("quantity_returned must be at least 1")
    order_item = line.order_item
    return_request = line.return_request
    if order_item.order_id != return_request.order_id:
        refuse("order_item does not belong to the return request's order")
    if line.quantity_returned > order_item.quantity:
        refuse(
            f"quantity_returned ({line.quantity_returned}) exceeds the "
            f"ordered quantity ({order_item.quantity}) for this line"
        )
    # PR182-delta1: lock the order row (the API path locks it first) so
    # direct ORM writers serialise on the same row before this probe.
    with transaction.atomic():
        Order.objects.select_for_update().filter(pk=order_item.order_id).values_list(
            "pk", flat=True
        ).first()
        others = ReturnRequestLine.objects.filter(order_item_id=order_item.pk).exclude(
            return_request__status=ReturnStatus.REJECTED
        )
        if line.pk is not None:
            others = others.exclude(pk=line.pk)
        already_returned = (
            others.aggregate(total=Sum("quantity_returned"))["total"] or 0
        )
        if already_returned + line.quantity_returned > order_item.quantity:
            refuse(
                f"cumulative quantity_returned ({already_returned + line.quantity_returned}) "
                f"exceeds the ordered quantity ({order_item.quantity}) for this line"
            )


class ReturnRequestLine(models.Model):
    """One order line's returned quantity within a return request.

    A return may name a subset of the order's lines (a partial return) or
    every line at its ordered quantity (a full return); a legacy return
    filed before this model has no lines at all, which reads as an empty
    list - never as an implied full return. The approval refund consumes
    these quantities where the refund seam needs an amount (see
    ``orders.returns``); the line itself moves no money and no stock.
    """

    return_request = models.ForeignKey(
        ReturnRequest,
        # CASCADE: a line is a record OF one request, with no referent
        # once that request is gone.
        on_delete=models.CASCADE,
        related_name="lines",
    )

    order_item = models.ForeignKey(
        OrderItem,
        # PROTECT: a sale's line must not vanish under a recorded return
        # (the same reason OrderItem.variant is PROTECT).
        on_delete=models.PROTECT,
        related_name="return_lines",
    )

    quantity_returned = models.PositiveIntegerField()

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("id",)
        verbose_name = "return request line"
        verbose_name_plural = "return request lines"
        constraints = [
            models.UniqueConstraint(
                fields=["return_request", "order_item"],
                name="orders_returnline_req_item_uidx",
            ),
            models.CheckConstraint(
                condition=Q(quantity_returned__gte=1),
                name="orders_returnline_qty_ck",
            ),
        ]

    def clean(self):
        super().clean()
        try:
            _validate_return_line(self)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

    def save(self, *args, **kwargs):
        # PR182-delta1: hold the validation lock through the insert.
        with transaction.atomic():
            _validate_return_line(self)
            return super().save(*args, **kwargs)

    def __str__(self):
        return (
            f"Return line #{self.pk}: {self.quantity_returned} of "
            f"order item #{self.order_item_id}"
        )


# The gateway order a stored capture names.
CLAIMED_ORDER_ID = KT("payload__payload__payment__entity__order_id")


class PaymentEvent(models.Model):
    """One delivery of one payment-provider webhook event.

    Recorded once per ``event_id`` and per signed-payload ``dedup_key``
    (#113); ``payload`` is a minimised/bounded copy. ``outcome`` says what
    the handler decided; ``order`` is SET_NULL so a refusal outlives its
    lookup. ``amount`` is NULL when the event carries none.
    """

    class Outcome(models.TextChoices):
        APPLIED = "applied", "Applied"
        REFUSED = "refused", "Refused"
        RECORDED = "recorded", "Recorded"

    # The provider's own event name. No `choices`: the provider may add event
    # types at any time, and a delivery it considers real must be recordable
    # even with no writer; the behaviour vocabulary is `outcome`.
    event_id = models.CharField(
        max_length=100,
        unique=True,
    )

    # Signed-payload dedup (#113); nullable so pre-#113 rows stay distinct.
    dedup_key = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
    )

    event_type = models.CharField(
        max_length=50,
    )

    order = models.ForeignKey(
        Order,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payment_events",
    )

    # The gateway payment the event is about (a refund event carries the one it
    # returned money against). Blank rather than NULL: "" says "the event named
    # no payment" without claiming one.
    gateway_payment_id = models.CharField(
        max_length=100,
        blank=True,
        default="",
    )

    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )

    payload = models.JSONField()

    outcome = models.CharField(
        max_length=10,
        choices=Outcome.choices,
        default=Outcome.RECORDED,
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Newest first, like OrderStatusEvent: the trail is read most recent.
        ordering = ("-created_at", "-id")
        verbose_name = "payment event"
        verbose_name_plural = "payment events"
        indexes = [
            # Replay queues (orders.replay) filter (event_type, outcome) and
            # walk the backlog in id order; the backlog alert shares the prefix.
            models.Index(
                fields=["event_type", "outcome", "id"],
                name="orders_pe_replay_idx",
            ),
            # Recorded-refund reconcile looks a payment up by gateway id and
            # refund event type (orders.recorded_refunds, orders.strand_healer).
            models.Index(
                fields=["gateway_payment_id", "outcome", "event_type"],
                name="orders_pe_gateway_idx",
            ),
            # The strand healer finds a waiting capture from its order.
            models.Index(
                CLAIMED_ORDER_ID,
                condition=Q(
                    order__isnull=True,
                    event_type=WEBHOOK_EVENT_CAPTURED,
                    outcome="recorded",
                ),
                name="orders_pe_waiting_idx",
            ),
            # The drain and backlog alert skip waiting rows without reading them.
            models.Index(
                fields=["id"],
                condition=Q(
                    order__isnull=False,
                    event_type=WEBHOOK_EVENT_CAPTURED,
                    outcome="recorded",
                ),
                name="orders_pe_queued_idx",
            ),
        ]

    def __str__(self):
        return f"{self.event_type} {self.event_id} ({self.outcome})"

    @classmethod
    def waiting_captures(cls):
        """Captures that arrived before any order held their gateway order id."""
        # Typed as text: SQLite's JSON-key lookups reject a plain string.
        claimed = ExpressionWrapper(CLAIMED_ORDER_ID, output_field=models.TextField())
        return cls.objects.annotate(claimed_order_id=claimed).filter(
            order__isnull=True,
            event_type=WEBHOOK_EVENT_CAPTURED,
            outcome=cls.Outcome.RECORDED,
        )


class GuestClaimCode(models.Model):
    """A one-time recovery code for a guest order whose token was lost (#82).

    The plaintext code leaves the server exactly once, in the recovery email
    to the order's ``guest_email``; only its SHA-256 hex digest is stored, so
    a database read never yields a usable code. Recovery supersedes every
    unconsumed code for the order, so at most one code is live at a time and
    ``attempts`` counts failed claims against that live code for the order.
    """

    # 30 minutes: long enough to read the email, short enough that a leaked
    # inbox window stays small.
    TTL = timedelta(minutes=30)

    # Failed presentations against the live code before it locks out; the
    # owner recovers a fresh code (recovery still needs their inbox).
    MAX_FAILED_ATTEMPTS = 5

    order = models.ForeignKey(
        Order,
        # CASCADE: a claim code is recovery state OF one order, with no
        # referent once that order is gone.
        on_delete=models.CASCADE,
        related_name="guest_claim_codes",
    )

    # SHA-256 hex (64 chars) of the emailed code; never the code itself.
    code_hash = models.CharField(max_length=64)

    expires_at = models.DateTimeField()

    # Set by a successful claim, and by a later recovery superseding this
    # code; either way the code can never be presented again.
    consumed_at = models.DateTimeField(null=True, blank=True)

    attempts = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")
        verbose_name = "guest claim code"
        verbose_name_plural = "guest claim codes"

    @staticmethod
    def hash_code(code):
        """The stored form of ``code``: its SHA-256 hex digest."""
        return hashlib.sha256(code.encode("utf-8")).hexdigest()

    @classmethod
    def expiry_from_now(cls, now=None):
        """The instant a code minted at ``now`` stops being claimable."""
        return (now or timezone.now()) + cls.TTL

    def consume(self, code_hash, now):
        """Atomically consume this code iff it is live and unlocked.

        One conditional UPDATE (the #152 watermark pattern): the row moves
        only while unconsumed, unexpired, matching ``code_hash`` and under
        the failed-attempt budget, so concurrent claims cannot both win.
        Returns True only for the caller that consumed it.
        """
        updated = (
            type(self)
            .objects.filter(
                pk=self.pk,
                code_hash=code_hash,
                consumed_at__isnull=True,
                expires_at__gt=now,
                attempts__lt=self.MAX_FAILED_ATTEMPTS,
            )
            .update(consumed_at=now)
        )
        if updated:
            self.consumed_at = now
        return bool(updated)

    def record_failed_attempt(self):
        """Atomically count one wrong presentation against this live code."""
        updated = (
            type(self)
            .objects.filter(pk=self.pk, consumed_at__isnull=True)
            .update(attempts=F("attempts") + 1)
        )
        if updated:
            self.attempts += 1
        return bool(updated)

    def __str__(self):
        # No digest and no code: this label lands in admin grids and logs.
        return f"Guest claim code #{self.pk} for order {self.order_id}"


class NumberedDocument(models.Model):
    """A consecutively numbered GST document with its content frozen."""

    financial_year = models.CharField(max_length=5)
    sequence = models.PositiveIntegerField()
    number = models.CharField(max_length=16, unique=True)
    issued_on = models.DateField()
    data = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True
        constraints = [
            models.UniqueConstraint(
                fields=("financial_year", "sequence"),
                name="%(class)s_year_sequence",
            )
        ]

    def __str__(self):
        return self.number


class Invoice(NumberedDocument):
    order = models.OneToOneField(
        Order, on_delete=models.PROTECT, related_name="invoice"
    )


class CreditNote(NumberedDocument):
    invoice = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, related_name="credit_notes"
    )
    # The event credited: "refund:<provider id>", "return:<pk>" or "closed:<pk>".
    # Not a key to Refund: recovery deletes and replaces refund rows, and the
    # provider's id is what stays with the money.
    source_key = models.CharField(max_length=120, unique=True)


class DocumentRefusal(models.Model):
    """Why the sweep could not yet issue a GST document for an order."""

    class Kind(models.TextChoices):
        INVOICE = "invoice", "Invoice"
        CREDIT_NOTE = "credit_note", "Credit note"

    order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="document_refusals"
    )
    kind = models.CharField(max_length=12, choices=Kind.choices)
    reason = models.CharField(max_length=200)
    attempted_at = models.DateTimeField()

    class Meta:
        verbose_name = "GST document problem"
        constraints = [
            models.UniqueConstraint(
                fields=("order", "kind"), name="documentrefusal_order_kind"
            )
        ]

    def __str__(self):
        return f"{self.get_kind_display()} for order {self.order_id}"
