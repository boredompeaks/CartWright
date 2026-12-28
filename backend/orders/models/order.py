from collections import namedtuple
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import models
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from common.money import quantize_money

from ..state import (
    FULFILMENT_STATUS_CHOICES,
    PAYMENT_METHOD_CHOICES,
    PAYMENT_METHOD_PREPAID,
    PAYMENT_STATUS_CHOICES,
    STATUS_CHOICES,
    STRANDED_PAYMENT_STATUSES,
    WEBHOOK_EVENT_CAPTURED,
)
from .coupon import Coupon
from .currency import default_currency
from .excluded_fields import (
    ORDER_EVENT_TIMESTAMP_FIELDS,
    ORDER_FULL_SAVE_EXCLUDED_FIELDS,
    ExcludedFieldBaseline,
)
from .lifecycle_guard import check_lifecycle_write
from .payment_event import PaymentEvent
from .refund import Refund

# Queryset writes cannot run the state machine, so they are refused.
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


class Order(ExcludedFieldBaseline, models.Model):
    """A checkout-created purchase.

    ``id`` is the internal key, ``order_number`` the customer reference. A row is
    an account order or a guest order, never both (see Meta constraints).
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

    # Nullable for guest checkout. PROTECT: an order is a financial record, so
    # erasing a person deidentifies the account and keeps the order.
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

    # A guest's only read credential: unguessable, unique, NULL for account
    # orders. Disclosed only by the minting checkout and a claim response; never
    # in URLs, logs, email or default serializer reads.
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
        """Stamp the event columns a fulfilment move completes.

        ``shipped`` stamps shipped_at and fulfilled_at, ``delivered`` stamps
        delivered_at (the return window's anchor). Written once; returns the names
        stamped so an ``update_fields`` writer can persist them.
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
        """Keep a stale instance's NULL from erasing a committed event stamp."""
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

    def save(self, *args, **kwargs):
        """Guard the lifecycle, stamp fulfilment events, keep committed values.

        This is the single writer of event stamps, because delivery has many
        callers (admin, bulk action, fulfil API, shipment lifecycle).
        """
        update_fields = kwargs.get("update_fields")
        adding = self._state.adding
        if self.pk is not None and not adding:
            if update_fields is None:
                self._refuse_mutated_excluded_fields()
            check_lifecycle_write(self, update_fields)
        if self.pk is not None:
            self._stamp_status_change(kwargs)
            self._preserve_committed_timestamps(kwargs.get("update_fields"))
            if update_fields is None:
                self._restore_committed_guest_token()
                if not self._state.adding:
                    kwargs["update_fields"] = self._full_save_fields()
        result = super().save(*args, **kwargs)
        self._rebaseline_excluded_after_save(adding, update_fields)
        return result

    def _refuse_mutated_excluded_fields(self):
        mutated = self._mutated_excluded_fields()
        if mutated:
            raise ValueError(
                "Order full save() with mutated gateway-owned field(s) "
                + ", ".join(mutated)
                + " would silently discard them; use explicit "
                "update_fields including the field(s) to persist them"
            )

    def _stamp_status_change(self, save_kwargs):
        """Stamp events for a written status change, extending update_fields."""
        update_fields = save_kwargs.get("update_fields")
        if update_fields is not None and "status" not in update_fields:
            return
        previous = (
            type(self)
            ._default_manager.filter(pk=self.pk)
            .values_list("status", flat=True)
            .first()
        )
        if previous is None or previous == self.status:
            return
        stamped = self.stamp_fulfilment_event(self.status)
        if stamped and update_fields is not None:
            save_kwargs["update_fields"] = set(update_fields) | set(stamped)

    def _restore_committed_guest_token(self):
        # A claim rotates the token with a queryset update; a stale full save
        # must not revive the revoked one.
        committed = (
            type(self)
            ._default_manager.filter(pk=self.pk)
            .values_list("guest_token", flat=True)
            .first()
        )
        if committed != self.guest_token:
            self.guest_token = committed

    def _full_save_fields(self):
        return [
            field.name
            for field in self._meta.concrete_fields
            if not field.primary_key
            and field.name not in ORDER_FULL_SAVE_EXCLUDED_FIELDS
        ]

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
        """Money still refundable: total_amount less processed and reserved refunds.

        ``total_amount`` is the captured amount (there is no Payment model). FAILED
        and lapsed PENDING rows deduct nothing.
        """
        return (
            quantize_money(self.total_amount)
            - Refund.refunded_total(self)
            - Refund.reserved_total(self)
        )
