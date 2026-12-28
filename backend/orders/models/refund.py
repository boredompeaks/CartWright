from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q, Sum
from django.utils import timezone

from common.money import quantize_money


class Refund(models.Model):
    """One refund attempt against an order's captured payment.

    ``kind`` records the request (FULL cleared the remaining balance), not the
    order's resulting state. ``status``:

    * PENDING - committed before the gateway call, so it reserves balance. Past
      ``reserved_until`` the sweep marks it FAILED ``reservation_expired``.
    * FAILED - no money moved; ``failure_code`` says why.
    * PROCESSED - the provider acknowledged it.

    NULL ``reserved_until`` means held indefinitely. ``gateway_attempted_at`` is
    committed before the call, so a crash cannot leave a row that reads as "no
    money moved": the sweep marks it ``reconcile_required`` and new refunds stay
    blocked until reconciliation.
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

    # When a PENDING reservation stops reducing the balance (NULL = never).
    # Cleared on FAILED/PROCESSED.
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

    # Set by reconcile_refund_attempts once the provider shows no refund for this
    # attempt; unblocks admission and is cleared by a new attempt.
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
        ]

    @classmethod
    def refunded_total(cls, order):
        """PROCESSED refunds against ``order``: money that actually moved."""
        total = cls.objects.filter(
            order=order,
            status=cls.Status.PROCESSED,
        ).aggregate(total=Sum("amount"))["total"]
        return quantize_money(total if total is not None else Decimal("0.00"))

    @classmethod
    def reserved_total(cls, order):
        """Money held by PENDING reservations that have not lapsed."""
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
        """Attempts that may have moved money and are still unresolved.

        FAILED ``reconcile_required``, or PENDING with attempt evidence and a lapsed
        reservation, unless absence was verified. Caller holds the Order row lock.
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
        # self-transitions pass; legal writers use _transition_refund.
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


# The refund FSM table (asserted by orders.refunds._transition_refund and
# by Refund.save above); lives beside the model like RETURN_ALLOWED_TRANSITIONS.
REFUND_ALLOWED_TRANSITIONS = {
    Refund.Status.PENDING: {Refund.Status.PROCESSED, Refund.Status.FAILED},
    Refund.Status.FAILED: {Refund.Status.PENDING},
    Refund.Status.PROCESSED: set(),
}
