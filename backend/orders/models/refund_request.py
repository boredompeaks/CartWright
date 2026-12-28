from django.conf import settings
from django.db import models
from django.db.models import Q

# A customer's refund request is not a ``Refund``: a PENDING Refund is a money
# reservation, a pending request only awaits a staff decision.


class RefundRequestStatus(models.TextChoices):
    """Module level so the partial unique index can use it."""

    PENDING = "pending", "Pending"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"


REFUND_REQUEST_STATUS_CHOICES = RefundRequestStatus.choices


class RefundRequest(models.Model):
    """A customer's ask for a refund; it moves no money.

    ``items`` holds order-item ids (empty = whole order), validated at the view.
    """

    Status = RefundRequestStatus

    order = models.ForeignKey(
        "orders.Order",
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
