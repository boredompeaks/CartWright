"""Shared logic for the admin dashboard and the /health/ endpoint."""

import logging
import tempfile
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.db import OperationalError, ProgrammingError, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import (
    Case,
    Count,
    F,
    IntegerField,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Greatest, TruncDate
from django.utils import timezone

from backoffice.timezones import site_timezone
from cart.models import Cart
from common.connection_budget import known_budget
from common.models import (
    NotificationDrainHeartbeat,
    NotificationIntent,
    NotificationOutbox,
)
from common.money import quantize_money
from orders.models import Order, Refund
from products.catalogue import catalogue_snapshot
from products.models import Product
from shipping.pricing import shipping_configured

from .alerts import (
    _recipients,
    notify_integration_outage,
    notify_low_stock,
    notify_out_of_stock,
)
from .models import SiteSettings

logger = logging.getLogger(__name__)


def sellable_queryset():
    """Products annotated with ``sellable``: active-variant stock summed
    (#108/#130 post-flip authority), falling back to the legacy column
    only for products with no variant rows at all. A product whose
    variants are all inactive is sellable 0, never its frozen legacy
    count."""
    return Product.objects.annotate(
        _variant_sum=Sum("variants__stock", filter=Q(variants__is_active=True)),
        _variant_count=Count("variants"),
    ).annotate(
        sellable=Case(
            When(_variant_count__gt=0, then=Coalesce(F("_variant_sum"), Value(0))),
            default=F("stock"),
            output_field=IntegerField(),
        )
    )


def _low_stock_threshold() -> int:
    # Read at call time, not import time: env-driven and overridable per test.
    return settings.LOW_STOCK_THRESHOLD


# "Paid" = money actually captured: confirmed/shipped/delivered.
# pending/cancelled never held money.
REVENUE_STATUSES = ("confirmed", "shipped", "delivered")

# Paid orders awaiting shipment; "shipped" is with the carrier and "pending"
# is payment-pending, not fulfilment-pending.
PENDING_FULFILMENT_STATUS = "confirmed"


def _net_paid_orders(queryset):
    """Annotate per-order gross payable (GMV) and net revenue, clamped at 0.00.

    Revenue is total_amount less tax, less PROCESSED refunds net of the tax
    they returned. Both are attributed to the order's created_at day.
    """
    # Subquery (not a join-aggregate) so the clamped net can be Sum()ed by day.
    processed = (
        Refund.objects.filter(order=OuterRef("pk"), status=Refund.Status.PROCESSED)
        .values("order")
        .annotate(amounts=Sum("amount"), nets=Sum(F("amount") - F("tax_amount")))
    )
    # alias(): only the over-capture check reads the gross refunded total, so the
    # dashboard aggregate carries one refund subquery per order, not two.
    return queryset.alias(
        _refunded_total=Coalesce(
            Subquery(processed.values("amounts")[:1]), Decimal("0.00")
        ),
    ).annotate(
        _gross_payable=F("total_amount"),
        _net_revenue=Greatest(
            F("total_amount")
            - F("tax_amount")
            - Coalesce(Subquery(processed.values("nets")[:1]), Decimal("0.00")),
            Value(Decimal("0.00")),
        ),
    )


def _log_refund_over_capture(annotated_qs):
    """Warn loudly when PROCESSED refunds exceed an order's captured total.

    Such rows are clamped to 0.00 by :func:`_net_paid_orders`; this log is
    what keeps that clamp from being silent.
    """
    bad_ids = list(
        annotated_qs.filter(_refunded_total__gt=F("total_amount")).values_list(
            "id", flat=True
        )
    )
    if bad_ids:
        logger.warning(
            "dashboard revenue: PROCESSED refunds exceed captured total_amount "
            "for %d paid order(s) %s; each order's net revenue clamped at 0.00",
            len(bad_ids),
            bad_ids,
        )


def get_sales_series(days=None):
    """Daily revenue + order counts over a trailing window of paid orders, zero-filling every day so the chart has no gaps.

    Uses the same REVENUE_STATUSES set as the gross-sales KPI; revenue is NET
    of PROCESSED refunds attributed to the order's day (see
    :func:`_net_paid_orders`), stays Decimal and is quantized to the paisa.
    """
    if days is None:
        # Read at call time, not import time: env-driven and test-overridable.
        days = settings.DASHBOARD_SALES_WINDOW_DAYS
    # A malformed env window must not produce an empty or reversed range.
    days = max(1, int(days))

    # Business days are the store's; a viewer's display zone must not move them.
    with timezone.override(site_timezone()):
        today = timezone.localdate()
        start = today - timedelta(days=days - 1)
        paid_in_window = _net_paid_orders(
            Order.objects.filter(
                status__in=REVENUE_STATUSES,
                created_at__date__gte=start,
                created_at__date__lte=today,
            )
        )
        _log_refund_over_capture(paid_in_window)
        rows = (
            paid_in_window.annotate(day=TruncDate("created_at"))
            .values("day")
            .annotate(
                revenue=Sum("_net_revenue"),
                gmv=Sum("_gross_payable"),
                orders=Count("id"),
            )
            .order_by("day")
        )
        by_day = {row["day"]: row for row in rows}
    series = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        row = by_day.get(day)
        series.append(
            {
                "date": day,
                "revenue": (
                    quantize_money(
                        row["revenue"] or Decimal("0.00"), settings.DEFAULT_CURRENCY
                    )
                    if row
                    else Decimal("0.00")
                ),
                "gmv": (
                    quantize_money(
                        row["gmv"] or Decimal("0.00"), settings.DEFAULT_CURRENCY
                    )
                    if row
                    else Decimal("0.00")
                ),
                "orders": row["orders"] if row else 0,
            }
        )
    return series


def connection_budget_detail() -> dict | None:
    """The connection budget, or None while it is not known yet."""
    budget = known_budget()
    if budget is None:
        return None
    return {
        "available": budget.available,
        "per_release": budget.per_release,
        "connections": budget.connections,
    }


def _media_writable() -> bool:
    try:
        settings.MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
        # Nameless where the filesystem allows it (O_TMPFILE): parallel probes
        # cannot collide and a killed process leaves nothing behind.
        with tempfile.TemporaryFile(dir=settings.MEDIA_ROOT) as probe:
            probe.write(b"ok")
            probe.flush()
        return True
    except Exception:
        return False


def _razorpay_mode() -> str:
    key = getattr(settings, "RAZORPAY_KEY_ID", "") or ""
    if key.startswith("rzp_test_"):
        return "test"
    if key.startswith("rzp_live_"):
        return "live"
    return "unset"


def _shipping_configured() -> bool:
    """Whether the store has at least one ACTIVE shipping method."""
    return shipping_configured()


def _alert_recipients_configured() -> bool:
    """Reuse the alert gate itself so the reported status cannot disagree with the sends it describes (T-20261118-010)."""
    return bool(_recipients())


def _channel_status_checks() -> dict:
    """Boolean-only status for the two channels that fail closed; the retest needs to see them without their values ever leaving the process (T-20261118-010)."""
    return {
        "alert_recipients_configured": _alert_recipients_configured(),
        "error_tracking_enabled": bool(settings.ERROR_TRACKING_ENABLED),
    }


# The migration that created the heartbeat store; its applied time is the
# fresh-deploy grace anchor (see _heartbeat_fresh).
HEARTBEAT_MIGRATION = ("common", "0020_notificationdrainheartbeat")


def _drain_interval_seconds() -> int:
    """Cadence of the scheduler actually running the drain (PR280-devin).

    Celery beat is the default scheduler, so an undeclared cadence follows
    ``CELERY_BEAT_DRAIN_OUTBOX_SECONDS`` and the stale window stays five
    beat ticks. A cron deployment (minute-based; see .env.reference) declares
    its real period via ``NOTIFICATION_DRAIN_INTERVAL_SECONDS`` instead:
    expiring stamps on a shorter Celery interval 503s health between
    successful cron drains. Non-positive/unparseable values are ignored
    rather than expiring every stamp.
    """
    for value in (
        getattr(settings, "NOTIFICATION_DRAIN_INTERVAL_SECONDS", None),
        getattr(settings, "CELERY_BEAT_DRAIN_OUTBOX_SECONDS", 60),
    ):
        try:
            seconds = int(value)
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            return seconds
    return 60


def _is_missing_heartbeat_table(exc, db_table) -> bool:
    """True only for a confirmed missing heartbeat relation (PR280-devin).

    When the driver reports a SQLSTATE/pgcode it is trusted exclusively:
    only 42P01 (UndefinedTable) qualifies, so e.g. 42703 (missing column
    on a present table) propagates instead of reading healthy -- a
    partially-migrated schema is a deploy defect, not the pre-heartbeat
    compatibility case. The message heuristic applies only when no code
    exists (SQLite "no such table"). Anything else must propagate, not
    degrade to the compatibility fallback.
    """
    cause = exc.__cause__
    code = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
    if code is not None:
        return code == "42P01"
    message = str(exc).lower()
    return db_table in message and (
        "does not exist" in message or "no such table" in message
    )


def _heartbeat_fresh(now) -> bool:
    """Drain liveness from the heartbeat stamp (#122 C4, owner Option A).

    A completed drain pass stamps ``NotificationDrainHeartbeat``; a stamp
    older than five drain intervals (the same window as the stale-row
    rule; see ``_drain_interval_seconds``) is a dead pipeline, even with an
    empty outbox. Before the first stamp ever lands, the grace clock runs
    from when the heartbeat migration was applied -- the deploy moment --
    for ``NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS``: within it, no stamp
    is healthy (the first drain simply has not run yet, so a fresh deploy's
    health gate cannot flap); past it, no stamp is a pipeline that never
    started. No migration record means the deploy cannot be dated, so the
    pre-heartbeat empty-is-healthy reading is preserved.
    """
    # PR280-devin finding 1: detect the unapplied heartbeat migration
    # BEFORE touching the heartbeat table. On a DB migrated only through
    # common.0019 the table does not exist, so querying it first crashed
    # /health/ with UndefinedTable instead of reaching this fallback.
    applied_at = (
        MigrationRecorder.Migration.objects.filter(
            app=HEARTBEAT_MIGRATION[0], name=HEARTBEAT_MIGRATION[1]
        )
        .values_list("applied", flat=True)
        .first()
    )
    if applied_at is None:
        return True
    try:
        # The atomic savepoint keeps a failed query from poisoning an
        # outer transaction (PostgreSQL aborts it on error).
        with transaction.atomic():
            stamped_at = NotificationDrainHeartbeat.last_stamped_at()
    except (ProgrammingError, OperationalError) as exc:
        # PR280-devin finding 1, second line: only a confirmed missing
        # heartbeat table takes the compatibility fallback; unrelated
        # database errors stay loud.
        if not _is_missing_heartbeat_table(
            exc, NotificationDrainHeartbeat._meta.db_table
        ):
            raise
        return True
    stale_before = now - timedelta(seconds=5 * _drain_interval_seconds())
    if stamped_at is not None:
        return stamped_at >= stale_before
    grace = timedelta(
        seconds=getattr(settings, "NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS", 86400)
    )
    return now - applied_at <= grace


def _notification_outbox_counts(now, stale_before) -> dict:
    """Every outbox bucket health reports, from one grouped aggregate query (#110 S2).

    ``claimable``/``claimable_stale`` are the drain's own predicate (PENDING/
    FAILED, due, unexpired): a due row still unclaimed five drain intervals
    after it came due (see ``_drain_interval_seconds``), or more claimable rows
    than one drain pass claims, is stale/backlogged worker evidence.
    ``failed_backoff`` and ``expired_undelivered`` are visibility only in the
    gate: a FAILED row inside its retry backoff is healthy, while a PENDING/
    FAILED row past ``expires_at`` can never be claimed again -- the mail is
    owed but unsendable, so that one *does* degrade (R4 count half).
    """
    status = NotificationOutbox.Status
    undelivered = Q(status__in=(status.PENDING, status.FAILED))
    return NotificationOutbox.objects.aggregate(
        dead=Count("pk", filter=Q(status=status.DEAD)),
        claimable=Count(
            "pk",
            filter=undelivered & Q(next_attempt_at__lte=now, expires_at__gt=now),
        ),
        claimable_stale=Count(
            "pk",
            filter=undelivered
            & Q(next_attempt_at__lt=stale_before, expires_at__gt=now),
        ),
        failed_backoff=Count(
            "pk", filter=Q(status=status.FAILED, next_attempt_at__gt=now)
        ),
        expired_undelivered=Count("pk", filter=undelivered & Q(expires_at__lte=now)),
    )


def _notification_intent_counts(now) -> dict:
    """Pending/dead intents plus the oldest replay-eligible pending age, one query.

    Only an unleased PENDING intent is replay-eligible: a live claim
    (``claimed_until`` in the future) means the replay worker is on it, so its
    age is not evidence of a stall (#110 S2). A pending intent older than five
    drain intervals with no lease is a replay that silently stopped.
    """
    status = NotificationIntent.Status
    row = NotificationIntent.objects.aggregate(
        pending=Count("pk", filter=Q(status=status.PENDING)),
        dead=Count("pk", filter=Q(status=status.DEAD)),
        oldest_pending_created_at=Min(
            "created_at",
            filter=Q(status=status.PENDING)
            & (Q(claimed_until__isnull=True) | Q(claimed_until__lte=now)),
        ),
    )
    oldest = row.pop("oldest_pending_created_at")
    row["oldest_pending_age_seconds"] = (
        max(0, int((now - oldest).total_seconds())) if oldest else 0
    )
    return row


def _notification_pipeline_healthy(now, stale_after, outbox, intents) -> bool:
    """Drain liveness from the S2 buckets: stale/backlogged claimable rows,
    expired-undelivered rows, an aged unleased intent, or a stale heartbeat
    stamp (see ``_heartbeat_fresh`` -- what catches a dead pipeline whose
    outbox happens to be empty, #122 C4 Option A).

    Deliberately NOT gated: DEAD counts and FAILED rows inside a future
    backoff. Both are reported, but a dead row is already terminal (alerting
    owns it) and a backed-off row is a retry in progress; gating on either
    would degrade deploys for the whole TTL (pinned, plan §5)."""
    if outbox["claimable_stale"]:
        return False
    limit = getattr(settings, "NOTIFICATION_OUTBOX_DRAIN_BATCH_SIZE", 100)
    if outbox["claimable"] > limit:
        return False
    if outbox["expired_undelivered"]:
        return False
    if intents["oldest_pending_age_seconds"] > stale_after:
        return False
    return _heartbeat_fresh(now)


# The notification check schema: every key health reports, with the value it
# takes when the database probe already failed. The DB-up computation starts
# from this and overwrites, so the two paths can never drift apart.
_NOTIFICATION_HEALTH_EMPTY = {
    "notification_outbox_healthy": False,
    "notification_dead_letters": 0,
    "notification_dead_letter_outbox": 0,
    "notification_dead_letter_intents": 0,
    "notification_pending_intents": 0,
    "notification_failed_backoff": 0,
    "notification_expired_undelivered": 0,
    "notification_oldest_pending_intent_age_seconds": 0,
}


def _notification_health_checks() -> dict:
    """All notification checks, from two grouped queries plus the heartbeat.

    ``notification_outbox_healthy`` is the only one of these the public probe
    carries (bool, no counts); the rest are staff-only visibility (#110 S2).
    """
    now = timezone.now()
    stale_after = 5 * _drain_interval_seconds()
    stale_before = now - timedelta(seconds=stale_after)
    outbox = _notification_outbox_counts(now, stale_before)
    intents = _notification_intent_counts(now)
    checks = dict(_NOTIFICATION_HEALTH_EMPTY)
    checks.update(
        notification_outbox_healthy=_notification_pipeline_healthy(
            now, stale_after, outbox, intents
        ),
        # Combined key kept for operators; the split says which store holds them.
        notification_dead_letters=outbox["dead"] + intents["dead"],
        notification_dead_letter_outbox=outbox["dead"],
        notification_dead_letter_intents=intents["dead"],
        notification_pending_intents=intents["pending"],
        notification_failed_backoff=outbox["failed_backoff"],
        notification_expired_undelivered=outbox["expired_undelivered"],
        notification_oldest_pending_intent_age_seconds=intents[
            "oldest_pending_age_seconds"
        ],
    )
    return checks


def _notification_health_unavailable() -> dict:
    """The notification checks when the database probe already failed: same
    keys, zeros/false, no second query that would raise the same error."""
    return dict(_NOTIFICATION_HEALTH_EMPTY)


def _database_reachable() -> bool:
    try:
        Order.objects.exists()
        Cart.objects.exists()
    except Exception:
        return False
    return True


def _shipping_check() -> bool:
    # Not part of `status`: an unconfigured store is pre-launch, not an outage.
    # An unmigrated database has no shipping table; other errors stay loud.
    try:
        return _shipping_configured()
    except OperationalError:
        return False


def _status(checks) -> str:
    healthy = (
        checks["database"]
        and checks["media_writable"]
        and checks["notification_outbox_healthy"]
    )
    return "ok" if healthy else "degraded"


def get_public_health() -> dict:
    """Only what the public probe publishes; no staff counts."""
    database = _database_reachable()
    notifications = (
        _notification_health_checks()
        if database
        else _notification_health_unavailable()
    )
    checks = {
        "database": database,
        "media_writable": _media_writable(),
        "shipping_configured": _shipping_check(),
        "notification_outbox_healthy": notifications["notification_outbox_healthy"],
    }
    return {"status": _status(checks), "checks": checks}


def get_health() -> dict:
    """The full staff payload; no network calls."""
    checks = _channel_status_checks()
    try:
        pending_orders = Order.objects.filter(status="pending").count()
        carts = Cart.objects.count()
        checks["database"] = True
    except Exception:
        pending_orders = None
        carts = None
        checks["database"] = False

    checks["media_writable"] = _media_writable()
    checks["smtp_configured"] = bool(
        settings.EMAIL_HOST_USER and settings.EMAIL_HOST_PASSWORD
    )
    checks["razorpay_mode"] = _razorpay_mode()
    checks["shipping_configured"] = _shipping_check()

    low_stock = 0
    out_of_stock = 0
    threshold = _low_stock_threshold()
    # Staff-only counts; the public probe carries only the healthy bool. Skipped
    # when DB down, already degraded (same key set, zeros/false).
    checks.update(
        _notification_health_checks()
        if checks["database"]
        else _notification_health_unavailable()
    )
    if checks["database"]:
        low_stock = (
            sellable_queryset().filter(sellable__gt=0, sellable__lte=threshold).count()
        )
        out_of_stock = sellable_queryset().filter(sellable=0).count()

    # Catalogue degradation counters: fixed keys and cache reads only, so the
    # probe stays cheap under load.
    catalogue = catalogue_snapshot()
    checks["catalogue_breaker_state"] = catalogue["breaker_state"]
    checks["catalogue_search_breaker_state"] = catalogue["search_breaker_state"]
    checks["catalogue_latency_ms"] = catalogue["latency_ms"]
    checks["catalogue_served"] = catalogue["served"]
    checks["catalogue_shed"] = catalogue["shed"]
    checks["catalogue_cache_hits"] = catalogue["cache_hits"]
    checks["catalogue_cache_misses"] = catalogue["cache_misses"]
    checks["catalogue_degraded"] = catalogue["degraded"]

    return {
        "status": _status(checks),
        "checks": checks,
        "pending_orders": pending_orders,
        "carts": carts,
        "low_stock": low_stock,
        "out_of_stock": out_of_stock,
        "low_stock_threshold": threshold,
        # The stock alert fires from check_stock_alerts (polled beside
        # /health/), never inside get_health: the monitor must not become the
        # outage.
        "stock_alert_checked": False,
    }


def check_integration_health():
    """General degraded-health alert, from the worker-driven drain tick (#110 S3).

    Replaces the /health/ probe's inline SMTP (a probe polled by release
    waiters must stay side-effect-free). ``get_health`` is DB-local and catches
    its own database failure, so this still reports a DB outage as degraded.
    Never raises; returns True when an alert mail left. The worker-alive caveat
    is inherent: a dead worker ticks nothing, which is why /health/ still
    reports the condition and release checks worker liveness separately.
    """
    health = get_health()
    if health["status"] == "ok":
        return False
    checks = health.get("checks") or {}
    checks_text = " ".join(f"{key}={value}" for key, value in checks.items())
    return notify_integration_outage(
        f"status={health.get('status')} {checks_text}".rstrip()
    )


def _alert_rows(queryset):
    """Render low/out-of-stock products as the alert payload dicts."""
    return [{"id": row.id, "name": row.name, "stock": row.sellable} for row in queryset]


def check_stock_alerts():
    """Low/out-of-stock breach detection + admin alert, using the same threshold the dashboard renders; dispatch is cooldown-deduped and log-only."""
    threshold = _low_stock_threshold()
    notify_low_stock(
        _alert_rows(sellable_queryset().filter(sellable__gt=0, sellable__lte=threshold))
    )
    notify_out_of_stock(_alert_rows(sellable_queryset().filter(sellable=0)))


def get_stats() -> dict:
    by_status = {status: 0 for status, _ in Order.STATUS_CHOICES}
    for row in Order.objects.values("status").annotate(n=Count("id")):
        by_status[row["status"]] = row["n"]

    paid_qs = _net_paid_orders(Order.objects.filter(status__in=REVENUE_STATUSES))
    _log_refund_over_capture(paid_qs)
    paid = paid_qs.aggregate(
        total=Sum("_net_revenue"), gross=Sum("_gross_payable"), n=Count("id")
    )
    paid_orders = paid["n"]
    revenue = quantize_money(paid["total"]) if paid_orders else Decimal("0")
    gmv = quantize_money(paid["gross"]) if paid_orders else Decimal("0")
    # AOV is net revenue per paid order; paid_orders guards the division.
    average_order_value = (
        quantize_money(revenue / paid_orders, settings.DEFAULT_CURRENCY)
        if paid_orders
        else Decimal("0.00")
    )

    settings_row = SiteSettings.load()
    return {
        "users": User.objects.count(),
        "products": Product.objects.count(),
        "orders_total": sum(by_status.values()),
        "orders_by_status": by_status,
        "average_order_value": str(average_order_value),
        "orders_pending_fulfilment": by_status[PENDING_FULFILMENT_STATUS],
        "revenue": str(revenue),
        "gmv": str(gmv),
        "recent_orders": list(
            Order.objects.order_by("-created_at").values(
                "id", "status", "total_amount", "created_at", "user_id"
            )[:10]
        ),
        "support_email": settings_row.support_email,
    }
