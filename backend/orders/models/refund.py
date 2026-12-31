from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q, Sum
from django.utils import timezone

from common.money import quantize_money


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

    * PENDING with a ``gateway_refund_id`` - the gateway holds the refund and
      has not decided. It stays reserved however old it is, is never sent
      again, and settles when the gateway answers processed or failed.
    * PENDING without one - a COMMITTED reservation. The row is written and committed
      before the gateway is called, so its amount reserves refundable
      balance while the provider call is in flight. A process that dies
      before settling leaves this value behind as forensic evidence; once
      ``reserved_until`` passes, the reservation stops reducing the balance
      and ``sweep_refund_reservations`` records the lapse as FAILED
      ``reservation_expired`` (the row is never deleted).
    * FAILED - no money moved. ``failure_code`` explains how the attempt
      failed; the reservation is released (its row deducts nothing) and the
      row remains as the attempt's trail.
    * PROCESSED - the gateway reported the refund processed; the money moved.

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
        # The gateway accepted the refund, then failed it; terminal.
        GATEWAY_FAILED = "gateway_failed", "Failed at the gateway"

    class Kind(models.TextChoices):
        FULL = "full", "Full"
        PARTIAL = "partial", "Partial"

    order = models.ForeignKey(
        "orders.Order", on_delete=models.CASCADE, related_name="refunds"
    )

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

        Only PROCESSED rows count: the gateway reported those processed,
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
    def covers_total(cls, order):
        """True when the refunds paid or held by the gateway add up to the order."""
        total = cls.objects.filter(
            Q(status=cls.Status.PROCESSED)
            | Q(status=cls.Status.PENDING, gateway_refund_id__isnull=False),
            order=order,
        ).aggregate(total=Sum("amount"))["total"]
        return total is not None and total >= quantize_money(order.total_amount)

    @property
    def awaits_gateway(self):
        """True while the gateway holds this refund and has not decided it."""
        return self.status == self.Status.PENDING and bool(self.gateway_refund_id)

    @property
    def accepted_by_gateway(self):
        """True once the gateway holds or has paid this refund."""
        return self.status == self.Status.PROCESSED or self.awaits_gateway

    @staticmethod
    def still_holding(now):
        """Which PENDING rows still reserve their amount at ``now``."""
        return (
            Q(gateway_refund_id__isnull=False)
            | Q(reserved_until__isnull=True)
            | Q(reserved_until__gt=now)
        )

    @classmethod
    def reserved_total(cls, order):
        """Money held by active PENDING reservations against ``order``.

        A reservation counts while the gateway holds it, while it has no
        expiry (NULL = held indefinitely, the conservative legacy default) or
        while its expiry is still in the future. A lapsed PENDING row stops reducing the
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
            .filter(cls.still_holding(now))
            .aggregate(total=Sum("amount"))["total"]
        )
        return quantize_money(total if total is not None else Decimal("0.00"))

    @classmethod
    def unresolved_attempts(cls, order, *, now=None, exclude_pk=None):
        """Rows whose gateway outcome may have moved money, still unresolved.

        Two shapes block a new reservation: a FAILED ``reconcile_required``
        row, and a PENDING row that carries attempt evidence but no gateway id
        and whose reservation has lapsed (the sweep has not recorded it yet). A row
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
                Q(
                    status=cls.Status.PENDING,
                    gateway_attempted_at__isnull=False,
                    gateway_refund_id__isnull=True,
                )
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
