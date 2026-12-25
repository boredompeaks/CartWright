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
from common.connection_budget import current_budget
from common.models import NotificationOutbox
from common.pressure import db_connection_usage
from orders.models import Order, PaymentEvent, Refund
from orders.recorded_refunds import _bindable_refund, _entity, _store_money
from orders.replay import recorded_capture_events, recorded_refund_events
from orders.state import WEBHOOK_EVENT_CAPTURED
from products.models import Product, ProductVariant


def _bookable_refunds():
    """pks of recorded refunds that the next drain pass can settle."""
    events = recorded_refund_events().exclude(gateway_payment_id="")
    orders = {
        payment: (pk, currency)
        for payment, pk, currency in Order.objects.filter(
            razorpay_payment_id__in=events.values("gateway_payment_id")
        ).values_list("razorpay_payment_id", "pk", "currency")
    }
    bound = []
    for event in events.filter(gateway_payment_id__in=list(orders)):
        entity = _entity(event.payload, "refund")
        order_pk, order_currency = orders[event.gateway_payment_id]
        amount = event.amount
        if amount is None:
            amount = _store_money(
                entity.get("amount"), entity.get("currency") or order_currency
            )
        refund_id = str(entity.get("id") or "")
        if _bindable_refund(event.gateway_payment_id, refund_id, amount):
            bound.append((event.pk, refund_id, order_pk))
    ledger = dict(
        Refund.objects.filter(
            gateway_refund_id__in=[refund_id for _, refund_id, _ in bound]
        ).values_list("gateway_refund_id", "order_id")
    )
    # A refund id already booked to another order stays recorded for good.
    return [
        pk
        for pk, refund_id, order_pk in bound
        if ledger.get(refund_id, order_pk) == order_pk
    ]


def _backlogs(now):
    """``{queue: owed rows}``: only work a drain can still complete."""
    return {
        # Past expires_at a row is never claimed again, only purged.
        "notification_outbox": NotificationOutbox.objects.filter(
            status__in=(
                NotificationOutbox.Status.PENDING,
                NotificationOutbox.Status.FAILED,
            ),
            expires_at__gt=now,
        ),
        "payment_events": PaymentEvent.objects.filter(
            Q(pk__in=recorded_capture_events().values("pk"))
            | Q(pk__in=_bookable_refunds())
        ),
    }


def collect_load():
    now = timezone.now()
    usage = db_connection_usage()
    if usage is not None:
        metrics.DB_CONNECTIONS.labels("in_use").set(usage[0])
        metrics.DB_CONNECTIONS.labels("limit").set(usage[1])
    budget = current_budget()
    for state in ("available", "per_release", "connections"):
        value = getattr(budget, state)
        if value is not None:
            metrics.DB_CONNECTION_BUDGET.labels(state).set(value)
    backlogs = _backlogs(now)
    for queue, rows in backlogs.items():
        owed = rows.aggregate(depth=Count("pk"), oldest=Min("created_at"))
        age = (now - owed["oldest"]).total_seconds() if owed["oldest"] else 0
        metrics.BACKLOG_DEPTH.labels(queue).set(owed["depth"])
        metrics.BACKLOG_AGE.labels(queue).set(max(age, 0))
    # Money for a payment or order this store does not hold: visible, never paged.
    recorded = (
        recorded_refund_events().count()
        + PaymentEvent.objects.filter(
            event_type=WEBHOOK_EVENT_CAPTURED,
            outcome=PaymentEvent.Outcome.RECORDED,
        ).count()
    )
    metrics.BACKLOG_WAITING.labels("payment_events").set(
        max(recorded - backlogs["payment_events"].count(), 0)
    )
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
    metrics.COLLECTED_AT.labels("drift").set(timezone.now().timestamp())
