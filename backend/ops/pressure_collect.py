"""Values too costly to compute per scrape, set on a Celery beat tick."""

from django.db.models import (
    Count,
    DecimalField,
    Exists,
    F,
    Min,
    OuterRef,
    Q,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from common import metrics
from common.models import NotificationOutbox
from common.pressure import db_connection_usage
from orders.models import PaymentEvent
from orders.state import WEBHOOK_EVENT_CAPTURED, WEBHOOK_REFUND_EVENTS
from products.models import Product, ProductVariant


def _backlogs():
    return {
        "notification_outbox": NotificationOutbox.objects.filter(
            status__in=(
                NotificationOutbox.Status.PENDING,
                NotificationOutbox.Status.FAILED,
            )
        ),
        # The replay queues of orders.replay. A refund naming no payment can
        # never be booked by them, so it is not owed work.
        "payment_events": PaymentEvent.objects.filter(
            Q(event_type=WEBHOOK_EVENT_CAPTURED)
            | (Q(event_type__in=WEBHOOK_REFUND_EVENTS) & ~Q(gateway_payment_id="")),
            outcome=PaymentEvent.Outcome.RECORDED,
        ),
    }


def collect_load():
    now = timezone.now()
    usage = db_connection_usage()
    if usage is not None:
        metrics.DB_CONNECTIONS.labels("in_use").set(usage[0])
        metrics.DB_CONNECTIONS.labels("limit").set(usage[1])
    for queue, rows in _backlogs().items():
        owed = rows.aggregate(depth=Count("pk"), oldest=Min("created_at"))
        age = (now - owed["oldest"]).total_seconds() if owed["oldest"] else 0
        metrics.BACKLOG_DEPTH.labels(queue).set(owed["depth"])
        metrics.BACKLOG_AGE.labels(queue).set(max(age, 0))
    metrics.COLLECTED_AT.labels("load").set(now.timestamp())


def drifted_products():
    """Products whose stored variant columns disagree with the variant rows.

    ``Product.stock`` is frozen once variants exist, so these columns are the
    stored aggregates that can drift.
    """
    rows = ProductVariant.objects.filter(product=OuterRef("pk"))
    active = rows.filter(is_active=True)
    cheapest = Subquery(
        active.values("product").annotate(value=Min("price")).values("value")
    )
    none = Value(-1, output_field=DecimalField(max_digits=10, decimal_places=2))
    return Product.objects.annotate(
        real_has=Exists(rows),
        real_active=Exists(active),
        real_min=Coalesce(cheapest, none),
        stored_min=Coalesce("variant_min_price", none),
    ).exclude(
        has_variants=F("real_has"),
        has_active_variants=F("real_active"),
        stored_min=F("real_min"),
    )


def collect_aggregate_drift():
    metrics.AGGREGATE_DRIFT.labels("catalogue").set(drifted_products().count())
