from django.conf import settings
from django.db import models

from ..state import STATUS_CHOICES, STATUS_EVENT_TRIGGERS
from .order import Order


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
