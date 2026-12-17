import contextlib
from datetime import timedelta
from decimal import Decimal

from django.conf import settings as dj_settings
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils.dateparse import parse_date
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from common.models import AuditEvent
from common.permissions import HasReportsRead, capability_required
from config.openapi import ERROR_ENVELOPE_REF
from orders.models import Order
from products.models import StockMovement

from . import alerts
from .alerts import check_payment_failure_spike
from .models import SiteSettings
from .services import (
    check_stock_alerts,
    get_health,
    get_sales_series,
    get_stats,
    sellable_queryset,
)

# Entitlement is resolved lazily inside the views below (getattr +
# literal fallbacks): removing a constant/guard in ops.entitlement must
# not crash URLconf/admin boot, and integrity tamper degrades the
# dashboard to an alarm + mask 0x01 instead of a 500.
FEATURE_EXPORTS = 0x02


def _entitlement_module():
    try:
        from ops import entitlement

        return entitlement
    except Exception:
        return None


def _record_serving_heartbeat():
    module = _entitlement_module()
    recorder = getattr(module, "record_serving_heartbeat", None)
    if recorder is not None:
        with contextlib.suppress(Exception):
            recorder()


def _feature_bit(module, name, fallback):
    resolver = getattr(module, "resolve_feature_bit", None)
    if resolver is not None:
        try:
            return int(resolver(name))
        except Exception:
            pass
    return fallback


def _entitlement_mask(context):
    entitlement = getattr(context, "entitlement", context)
    mask = getattr(entitlement, "feature_mask", None)
    try:
        return int(mask or 0)
    except (TypeError, ValueError):
        return 0


# Page size for the audit-log table (presentation constant, not deployment
# config).
AUDIT_PAGE_SIZE = 50

# What the anonymous probe may carry: release waiters gate on the HTTP status
# alone, so the body needs only the checks that drive it plus the pre-launch
# shipping marker. A whitelist, not a blacklist.
PUBLIC_HEALTH_CHECKS = ("database", "media_writable", "shipping_configured")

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
    """Public health endpoint: deploy-relevant checks only, no network calls; 200 ok / 503 degraded is the contract release waiters poll."""
    health = get_health()
    # Integration-outage alert beside the existing detection; log-only
    # dispatch cannot alter the response.
    if health["status"] != "ok":
        # Best-effort detail: render whatever keys are present rather than
        # assuming `checks`, so an alert never 500s the probe that tripped it.
        # The full payload is deliberate: the mailbox is the staff surface.
        checks = health.get("checks") or {}
        checks_text = " ".join(f"{key}={value}" for key, value in checks.items())
        alerts.notify_integration_outage(
            f"status={health.get('status')} {checks_text}".rstrip()
        )
    return JsonResponse(
        _public_health(health), status=200 if health["status"] == "ok" else 503
    )


@extend_schema(
    description="The full probe payload behind ``reports.read``: a ``status`` "
    "of ok/degraded, a ``checks`` object, and staff counters (pending "
    "orders, carts, low/out-of-stock counts and threshold).",
    responses={
        200: OpenApiTypes.OBJECT,
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
    },
)
@api_view(["GET"])
@permission_classes([HasReportsRead])
def health_detail(request):
    """GET /api/v1/admin/health/ — the full probe payload behind ``reports.read``, the same capability that gates the dashboard."""
    return Response(get_health())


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
def compliance_snapshot(request):
    """GET /admin/compliance-snapshot/ — signed air-gap snapshot (JSON).

    Format ``cartwright-compliance-snapshot-v1`` (see
    ``ops.entitlement.build_compliance_snapshot``): the exact telemetry-v1
    payload, an Ed25519 signature over its canonical JSON, and the
    deployment-local public key. Behind ``reports.read`` like the dashboard.
    """
    _record_serving_heartbeat()
    module = _entitlement_module()
    builder = getattr(module, "build_compliance_snapshot", None)
    if builder is None:
        return HttpResponse("Payment Required", status=402)
    try:
        snapshot = builder(period=request.GET.get("period") or None)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception:
        # Integrity tamper fails closed (402), never a signed snapshot.
        return HttpResponse("Payment Required", status=402)
    return JsonResponse(snapshot)


def _parse_dashboard_range(request):
    """(start, end) inclusive dates from ?start/?end, or (None, None)."""
    raw_start = request.GET.get("start")
    raw_end = request.GET.get("end")
    if not raw_start or not raw_end:
        return None, None
    try:
        start = parse_date(raw_start)
        end = parse_date(raw_end)
    except ValueError:
        return None, None
    if start is None or end is None or end < start:
        return None, None
    return start, end


def _requested_days(request):
    """?days as a positive int, or None when absent/malformed."""
    raw_days = request.GET.get("days")
    if not raw_days:
        return None
    try:
        return max(1, int(raw_days))
    except (TypeError, ValueError):
        return None


def _range_blocked(kpi_context, ent_module, range_start, range_end, exports_allowed):
    """Whether an explicit range needs the exports bit and lacks it."""
    if (range_end - range_start).days < 7:
        return False
    range_blocker = getattr(ent_module, "date_range_blocked", None)
    if range_blocker is None:
        return not exports_allowed
    with contextlib.suppress(Exception):
        return bool(range_blocker(kpi_context.entitlement, range_start, range_end))
    return not exports_allowed


def _dashboard_sales_window(request, kpi_context, ent_module, exports_allowed):
    """(sales_days, range_start, range_end, blocked) for the sales series.

    Explicit ?start/?end are kept as a real inclusive range (the series and
    its label use them); ?days stays a trailing window. Ranges over 7 days
    need the exports bit, never a silent truncation. Whatever the licence
    allows, the rendered window is clamped to DASHBOARD_SALES_WINDOW_DAYS:
    the setting - not a staff-supplied number - bounds the chart allocation
    (#PR332; the chart includes BOTH endpoints, so a Nov 1..Nov 8 range is
    eight days even when ?days says seven).
    """
    requested_days = _requested_days(request)
    range_start, range_end = _parse_dashboard_range(request)
    window_days = max(1, int(dj_settings.DASHBOARD_SALES_WINDOW_DAYS))
    if range_start is not None:
        if _range_blocked(
            kpi_context, ent_module, range_start, range_end, exports_allowed
        ):
            return None, None, None, True
        # The series renders the range whenever one is valid, so the range's
        # inclusive length - not the submitted ?days - is the real window.
        range_days = (range_end - range_start).days + 1
        if range_days > window_days:
            range_start = range_end - timedelta(days=window_days - 1)
            range_days = window_days
        requested_days = range_days
    elif requested_days is not None:
        if requested_days > 7 and not exports_allowed:
            return None, None, None, True
        requested_days = min(requested_days, window_days)
    if requested_days is not None:
        return requested_days, range_start, range_end, False
    if exports_allowed:
        return (
            window_days,
            range_start,
            range_end,
            False,
        )
    # The bare dashboard is the same window as ?days=7: both are bounded by
    # the setting, so a deployment configured below seven days agrees.
    return min(7, window_days), range_start, range_end, False


def _kpi_context(ent_module):
    """Monthly KPI context; degrades to the safe builder on integrity tamper."""
    try:
        from .services import get_monthly_kpi_summary

        return get_monthly_kpi_summary()
    except Exception:
        safe_builder = getattr(ent_module, "build_monthly_kpi_context_safe", None)
        if safe_builder is None:
            raise
        return safe_builder()


def _sales_chart_context(sales_series, range_start, range_end):
    """Chart label, aria summary and bar scale for the sales series."""
    total_revenue = sum((day["revenue"] for day in sales_series), Decimal("0.00"))
    total_orders = sum(day["orders"] for day in sales_series)
    if range_start is not None:
        label = f"{range_start.isoformat()} to {range_end.isoformat()}"
        summary_prefix = f"Sales over time for {label}"
    else:
        label = f"Last {len(sales_series)} days"
        summary_prefix = f"Sales over time for the last {len(sales_series)} days"
    return {
        "sales_max_revenue": max(day["revenue"] for day in sales_series),
        "sales_summary": (
            f"{summary_prefix}: {total_orders} paid orders, "
            f"total revenue ₹{total_revenue}"
        ),
        "sales_window_label": label,
    }


@capability_required("reports.read")
def dashboard(request):
    """Store dashboard: revenue, order and inventory aggregates, gated by ``reports.read`` (finance, marketing, admin) rather than blanket staff access."""
    # A dashboard hit is proof this process is a serving app node.
    _record_serving_heartbeat()
    # KPI surface: direct helper raises on integrity tamper; the dashboard
    # itself must not 500 the whole admin — degrade to mask 0x01 + alarm.
    ent_module = _entitlement_module()
    kpi_context = _kpi_context(ent_module)
    exports_bit = _feature_bit(ent_module, "EXPORTS", FEATURE_EXPORTS)
    exports_allowed = bool(_entitlement_mask(kpi_context) & exports_bit)
    # Date-range entitlement: explicit ranges over 7 days need the exports
    # bit; without it the answer is 402, never a silent truncation. A valid
    # explicit range is passed through to the series (historical report),
    # not collapsed to a trailing day count.
    sales_days, range_start, range_end, range_blocked = _dashboard_sales_window(
        request, kpi_context, ent_module, exports_allowed
    )
    if range_blocked:
        return HttpResponse("Payment Required", status=402)
    health = get_health()
    stats = get_stats()
    sales_series = get_sales_series(days=sales_days, start=range_start, end=range_end)
    # The dashboard load is a natural alert poll for stock breaches; log-only
    # and cooldown-deduped, so page views cannot mail-bomb anyone.
    check_stock_alerts()
    # The payment-failure spike detector's production call site; its audit
    # query is skipped when ALERT_RECIPIENTS is empty.
    check_payment_failure_spike()

    # Chart helpers: bar heights scale against the busiest day, and the aria
    # summary gives screen readers the real totals.
    chart = _sales_chart_context(sales_series, range_start, range_end)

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

    return render(
        request,
        "ops/dashboard.html",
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
            "sales_max_revenue": chart["sales_max_revenue"],
            "sales_summary": chart["sales_summary"],
            "sales_window_label": chart["sales_window_label"],
            "kpi_context": kpi_context,
            "entitlement": kpi_context.entitlement,
        },
    )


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
    # PR177-delta1: template lookup of detail.items resolves a detail key
    # named "items" first, so precompute its items here instead.
    for entry in page:
        entry.detail_items = (
            list(entry.detail.items()) if isinstance(entry.detail, dict) else []
        )
    return render(
        request,
        "ops/audit_log.html",
        {
            "title": "Audit log",
            "entries": page,
            "filter_querystring": filter_params.urlencode(),
        },
    )
