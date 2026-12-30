from decimal import Decimal

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_date
from drf_spectacular.utils import extend_schema
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from accounts.api_key_auth import accepts_api_key
from backoffice.audit_format import format_audit_entry
from common import pressure
from common.admission import admission_snapshot
from common.models import AuditEvent
from common.permissions import (
    HasReportsRead,
    capability_required,
    may_view_audit,
)
from config.openapi import ERROR_ENVELOPE_REF
from orders.models import Order
from products.models import StockMovement

from .alerts import check_payment_failure_spike, last_backup_at
from .models import SiteSettings
from .services import (
    check_stock_alerts,
    connection_budget_detail,
    get_health,
    get_sales_series,
    get_stats,
    sellable_queryset,
)

# Page size for the audit-log table (presentation constant, not deployment
# config).
AUDIT_PAGE_SIZE = 50

# What the anonymous probe may carry: release waiters gate on the HTTP status
# alone, so the body needs only the checks that drive it plus the pre-launch
# shipping marker. A whitelist, not a blacklist -- counts and ages stay staff-only
# (notification_outbox_healthy is the one notification bool the status depends on).
PUBLIC_HEALTH_CHECKS = (
    "database",
    "media_writable",
    "shipping_configured",
    "notification_outbox_healthy",
)

# Top-level keys /health/ strips; get_health() still computes them for the
# dashboard and health_detail.
STAFF_ONLY_HEALTH_KEYS = frozenset(
    {
        "pending_orders",
        "carts",
        "low_stock",
        "out_of_stock",
        "low_stock_threshold",
        "stock_alert_checked",
    }
)


def _public_health(health):
    """Project get_health()'s full payload onto the public contract.

    Subtract by name rather than rebuilding: the error-envelope seam substitutes arbitrary 503 bodies, and dropping unknown keys would swallow the envelope the middleware is about to wrap.
    """
    body = {k: v for k, v in health.items() if k not in STAFF_ONLY_HEALTH_KEYS}
    checks = body.get("checks")
    if checks is not None:
        body["checks"] = {k: v for k, v in checks.items() if k in PUBLIC_HEALTH_CHECKS}
    return body


def health(request):
    """Public health endpoint: deploy-relevant checks only, no network calls; 200 ok / 503 degraded is the contract release waiters poll.

    Deliberately side-effect-free: alerting for a degraded pipeline runs from
    the worker tick (``common.tasks.drain_notification_outbox``), never from a
    probe that may be polled by every release waiter and blackbox check.
    """
    health = get_health()
    body = {**_public_health(health), "load": pressure.current()["state"]}
    return JsonResponse(body, status=200 if health["status"] == "ok" else 503)


# The staff probe payload (ops.services.get_health). ``checks`` is a named
# map of booleans, the razorpay mode string and notification counters, so its
# values are declared as that union instead of an opaque object.
_HEALTH_DETAIL_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "degraded"]},
        "checks": {
            "type": "object",
            # One union branch per JSON type actually emitted: `integer` is a
            # subset of `number`, and `oneOf` would reject an integral value
            # (catalogue_latency_ms is a float) if both were listed.
            "additionalProperties": {
                "oneOf": [
                    {"type": "boolean"},
                    {"type": "number"},
                    {"type": "string"},
                ]
            },
        },
        "pending_orders": {"type": "integer", "nullable": True},
        "carts": {"type": "integer", "nullable": True},
        "low_stock": {"type": "integer"},
        "out_of_stock": {"type": "integer"},
        "low_stock_threshold": {"type": "integer"},
        "stock_alert_checked": {"type": "boolean"},
        "admission": {"type": "object", "additionalProperties": True},
        "connection_budget": {
            "type": "object",
            "nullable": True,
            "properties": {
                "available": {"type": "integer", "nullable": True},
                "per_release": {"type": "integer", "nullable": True},
                "connections": {"type": "integer"},
            },
        },
        "pressure": {
            "type": "object",
            "properties": {
                "state": {"type": "string", "enum": list(pressure.STATES)},
                "reasons": {"type": "array", "items": {"type": "string"}},
                "window_seconds": {"type": "integer"},
            },
        },
    },
    "required": [
        "status",
        "checks",
        "pending_orders",
        "carts",
        "low_stock",
        "out_of_stock",
        "low_stock_threshold",
        "stock_alert_checked",
    ],
}


@extend_schema(
    description="The full probe payload behind ``reports.read``: a ``status`` "
    "of ok/degraded, a ``checks`` object, and staff counters (pending "
    "orders, carts, low/out-of-stock counts and threshold).",
    responses={
        200: _HEALTH_DETAIL_SCHEMA,
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
    },
)
@api_view(["GET"])
@accepts_api_key("reports.read")
@permission_classes([HasReportsRead])
def health_detail(request):
    """GET /api/v1/admin/health/ — the full probe payload behind ``reports.read``, the same capability that gates the dashboard."""
    health = get_health()
    # Staff only and never part of ``status``; absent until a first backup.
    last = last_backup_at() if health["checks"]["database"] else None
    if last is not None:
        age = timezone.now() - last
        health["checks"]["backup_age_hours"] = int(age.total_seconds() // 3600)
    return Response(
        {
            **health,
            "admission": admission_snapshot(),
            "pressure": pressure.current(),
            "connection_budget": connection_budget_detail(),
        }
    )


def _absolute_media_url(request, file_field):
    """The public absolute URL of an uploaded media file, or None when unset. Absolute because the storefront is on a different origin; None because "" is indistinguishable from a broken path."""
    if not file_field:
        return None
    return request.build_absolute_uri(file_field.url)


def api_settings(request):
    """Public store settings consumed by the frontend (contact channels)."""
    row = SiteSettings.load()
    return JsonResponse(
        {
            # Keys are listed explicitly, never a model dump, so a future
            # column is not disclosed by accident.
            "name": row.name,
            "logo": _absolute_media_url(request, row.logo),
            "locale": row.locale,
            "maintenance_mode": row.maintenance_mode,
            "support_email": row.support_email,
            "support_phone": row.support_phone,
            "whatsapp_number": row.whatsapp_number,
            "whatsapp_message": row.whatsapp_message,
            "instagram_url": row.instagram_url,
            # The RESOLVED window, not the raw column, so the storefront never
            # keeps its own copy of the default.
            "return_window_days": row.resolved_return_window_days(),
        }
    )


@capability_required("reports.read")
def dashboard(request):
    """Store dashboard: revenue, order and inventory aggregates, gated by ``reports.read`` (finance, marketing, admin) rather than blanket staff access."""
    health = get_health()
    stats = get_stats()
    sales_series = get_sales_series()
    # The dashboard load is a natural alert poll for stock breaches; log-only
    # and cooldown-deduped, so page views cannot mail-bomb anyone.
    check_stock_alerts()
    # The payment-failure spike detector's production call site; its audit
    # query is skipped when ALERT_RECIPIENTS is empty.
    check_payment_failure_spike()

    # Chart helpers: bar heights scale against the busiest day, and the aria
    # summary gives screen readers the real totals.
    sales_max_revenue = max(day["revenue"] for day in sales_series)
    sales_total_revenue = sum((day["revenue"] for day in sales_series), Decimal("0.00"))
    sales_total_gmv = sum((day["gmv"] for day in sales_series), Decimal("0.00"))
    sales_total_orders = sum(day["orders"] for day in sales_series)
    sales_summary = (
        f"Sales over time for the last {len(sales_series)} days: "
        f"{sales_total_orders} paid orders, total revenue ₹{sales_total_revenue}"
    )
    if settings.TAX_POLICY_ENABLED:
        sales_summary += f", gross payable (GMV) ₹{sales_total_gmv}"

    # One batched pk -> username fetch (no N+1); a user that vanishes between
    # get_stats() and here degrades to a dash, never a 500.
    user_ids = {row["user_id"] for row in stats["recent_orders"]}
    users = User.objects.in_bulk(user_ids)
    recent_orders = []
    for row in stats["recent_orders"]:
        user = users.get(row["user_id"])
        recent_orders.append({**row, "username": user.username if user else "—"})

    recent_movements = StockMovement.objects.select_related("product", "created_by")[
        :10
    ]

    low_stock_items = (
        sellable_queryset()
        .filter(sellable__gt=0, sellable__lte=health["low_stock_threshold"])
        .order_by("sellable")[:10]
    )
    out_of_stock_items = sellable_queryset().filter(sellable=0).order_by("name")[:10]

    context = admin.site.each_context(request)
    context.update(
        {
            "title": "Store dashboard",
            "health": health,
            "stats": stats,
            "recent_orders": recent_orders,
            "recent_movements": recent_movements,
            "low_stock_items": low_stock_items,
            "out_of_stock_items": out_of_stock_items,
            "status_choices": Order.STATUS_CHOICES,
            "sales_series": sales_series,
            "sales_max_revenue": sales_max_revenue,
            "sales_summary": sales_summary,
            "backoffice_live_refresh": True,
            "show_activity": may_view_audit(request.user),
        }
    )
    return render(request, "ops/dashboard.html", context)


@capability_required("staff.manage")
def audit_log(request):
    """Audit-log route: the staff-gated reader for the privileged-action trail, behind ``staff.manage`` (admin only) because it names actors across every domain.

    Reads the append-only ``AuditEvent`` ledger (not Django's ``LogEntry``):
    ``created_at`` is When, ``actor`` is Actor, ``event_type``/``category`` is
    Action, ``detail`` (incl. ``object_repr``) and ``request_id`` are Details.
    Filters: ``actor`` (exact username), ``type`` (exact ``event_type`` value),
    ``date`` (``YYYY-MM-DD`` on ``created_at``; malformed/impossible dates are ignored).

    Decision (#186): ``AuditEvent`` is the sole source for this page, and
    every money/order-state writer feeds it at write time — the refund
    seam, the admin fulfil/cancel API and Django-admin auto-logging all
    record their ``AuditEvent`` beside the ``LogEntry`` (the admin mirror
    in ``common.admin.RoleAwareModelAdmin`` skips writers that already
    recorded a structured twin, so each action appears exactly once).
    No read-time union is needed, which keeps the page on the single
    indexed ledger. ``LogEntry`` rows remain the Django-admin object
    history, not a second page source.
    The ``-created_at, -id`` ordering is backed by the ``AuditEvent`` Meta
    index ``auditevent_created_id_idx``.
    """
    # Only ``actor`` is joined: rendering never touches the live ``order``
    # row, whose label carries the guest email (see the template).
    entries = AuditEvent.objects.select_related("actor").order_by("-created_at", "-id")
    actor = request.GET.get("actor")
    if actor:
        entries = entries.filter(actor__username=actor)
    event_type = request.GET.get("type")
    if event_type:
        entries = entries.filter(event_type=event_type)
    raw_date = request.GET.get("date")
    if raw_date:
        # ``parse_date`` raises for impossible dates (2026-02-30), not just
        # malformed ones; both are ignored like the absent filter.
        try:
            day = parse_date(raw_date)
        except ValueError:
            pass
        else:
            if day:
                entries = entries.filter(created_at__date=day)
    # Active filters ride the pagination links: page is the one param the
    # links replace, so ``?type=...&page=2`` stays within the filtered set.
    filter_params = request.GET.copy()
    filter_params.pop("page", None)
    paginator = Paginator(entries, AUDIT_PAGE_SIZE)
    page = paginator.get_page(request.GET.get("page"))
    for entry in page:
        entry.display = format_audit_entry(entry)
    context = admin.site.each_context(request)
    context.update(
        {
            "title": "Audit log",
            "entries": page,
            "filter_querystring": filter_params.urlencode(),
        }
    )
    return render(request, "ops/audit_log.html", context)
