from django.db import models
from django.db.models import ExpressionWrapper, Q
from django.db.models.fields.json import KT

from ..state import WEBHOOK_EVENT_CAPTURED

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
        "orders.Order",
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
