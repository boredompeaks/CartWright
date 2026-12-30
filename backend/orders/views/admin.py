"""Staff-facing order seam: the unscoped order book plus the two lifecycle
writers staff drive directly (fulfil one step, cancel). State changes go
through ``orders.state``, and the page-size contract is shared with
``order.py``.
"""

from django.contrib.admin.models import CHANGE
from django.core.paginator import Paginator
from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from accounts.api_key_auth import accepts_api_key
from accounts.models import ApiKey
from common.audit import log_api_action
from common.idempotency import IDEMPOTENCY_PARAMETER, idempotent_write
from common.models import AuditEvent
from common.permissions import (
    HasOrdersCancel,
    HasOrdersFulfill,
    HasOrdersRead,
    user_has_capability,
)
from config.openapi import ERROR_ENVELOPE_REF, enum_ref_field

# A cancelled checkout releases its holds in the same transaction.
from products.models import StockReservation

# Carrier cancel is called through the module so tests patching
# ``shipping.lifecycle.cancel_shipment_booking`` keep their seam.
from shipping import lifecycle as shipping_lifecycle

# Per-transition side effects, shared with the payment writer.
from ..events import notify_transition
from ..models import Order, OrderStatusEvent
from ..serializers import OrderSerializer, with_order_read_relations

# Order machine (transition table, gate, step map) lives in orders.state.
from ..state import (
    ADMIN_FULFILMENT_NEXT,
    ALLOWED_TRANSITIONS,
    CAPTURED_MONEY_PAYMENT_STATUSES,
    FULFILMENT_QUEUE_STATUSES,
    PAYMENT_METHOD_COD,
    TRIGGER_ADMIN_API_CANCEL,
    TRIGGER_ADMIN_API_FULFIL,
    fulfilment_for_status,
    precondition_failures,
    transition_allowed,
)

# Same page-number envelope and page-size cap as the customer history.
from .order import HISTORY_PAGE_SIZE_QUERY_PARAM, _history_page_size
from .order_filters import OrderFilters, filter_orders, refuse_unknown

_ORDER_PAGE = inline_serializer(
    name="AdminOrderPage",
    fields={
        "count": serializers.IntegerField(),
        "total_pages": serializers.IntegerField(),
        "current_page": serializers.IntegerField(),
        "next_page": serializers.BooleanField(),
        "previous_page": serializers.BooleanField(),
        "results": OrderSerializer(many=True, read_only=True),
    },
)
_ORDER_TRANSITION = inline_serializer(
    name="AdminOrderTransition",
    fields={
        "message": serializers.CharField(),
        "order_id": serializers.IntegerField(),
        "status": enum_ref_field("OrderStatusEnum"),
    },
)
_FULFIL_REQUEST = inline_serializer(
    name="AdminOrderFulfillRequest",
    fields={
        "to_status": enum_ref_field(
            "OrderStatusEnum",
            required=False,
            help_text="The status this call should move the order to. Refused "
            "(409) unless it is the order's next step. Required with an API key.",
        )
    },
)
_PAGE_PARAMS = [
    OpenApiParameter(
        name="page", type=int, location=OpenApiParameter.QUERY, required=False
    ),
    OpenApiParameter(
        name=HISTORY_PAGE_SIZE_QUERY_PARAM,
        type=int,
        location=OpenApiParameter.QUERY,
        required=False,
        description="Page size, clamped to the configured maximum.",
    ),
]


@extend_schema(
    description="All filters given must match. Unknown query names and values that "
    "cannot match are refused. In a URL, write the `+` of a time offset as `%2B`.",
    parameters=[OrderFilters, *_PAGE_PARAMS],
    responses={
        200: _ORDER_PAGE,
        400: ERROR_ENVELOPE_REF,
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
    },
)
@api_view(["GET"])
@accepts_api_key("orders.read")
@permission_classes([HasOrdersRead])
def admin_order_list(request):
    """GET /api/v1/admin/orders/ — every order, staff eyes only: ``orders.read``
    is the gate, so the queryset is unscoped unlike the customer list."""
    refuse_unknown(request.query_params, "page", HISTORY_PAGE_SIZE_QUERY_PARAM)
    orders = filter_orders(
        with_order_read_relations(Order.objects), request.query_params
    ).order_by("-created_at", "-id")

    paginator = Paginator(
        orders,
        _history_page_size(request.query_params.get(HISTORY_PAGE_SIZE_QUERY_PARAM)),
    )
    page = paginator.get_page(request.query_params.get("page", 1))

    serializer = OrderSerializer(page.object_list, many=True)
    return Response(
        {
            "count": paginator.count,
            "total_pages": paginator.num_pages,
            "current_page": page.number,
            "next_page": page.has_next(),
            "previous_page": page.has_previous(),
            "results": serializer.data,
        }
    )


@extend_schema(
    responses={
        200: OrderSerializer,
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
    },
)
@api_view(["GET"])
@accepts_api_key("orders.read")
@permission_classes([HasOrdersRead])
def admin_order_detail(request, order_id):
    """GET /api/v1/admin/orders/:id/ — one order, staff eyes only. Unlike the
    customer detail there is no ownership scoping, so an unknown id is a
    plain uniform 404."""
    try:
        order = with_order_read_relations(Order.objects).get(id=order_id)
    except Order.DoesNotExist:
        return Response({"error": "Order not found"}, status=status.HTTP_404_NOT_FOUND)

    return Response(OrderSerializer(order).data)


def _cancel_bookings(order):
    for shipment in order.shipments.all():
        shipping_lifecycle.cancel_shipment_booking(shipment)


def _may_fulfil(user, order):
    """Whether ``user`` may advance ``order`` one fulfilment step. There are two
    authorities: ``orders.read`` (or superuser) is unscoped, while a caller
    holding only ``orders.fulfill`` is scoped to the fulfilment queue."""
    if user.is_superuser or user_has_capability(user, "orders.read"):
        return True
    return user_has_capability(user, "orders.fulfill") and (
        order.status in FULFILMENT_QUEUE_STATUSES
    )


def _requested_status(request):
    """``(to_status, error)``; None when a caller that may omit it did."""
    body = request.data if isinstance(request.data, dict) else {}
    if "to_status" not in body:
        if isinstance(request.auth, ApiKey):
            return None, "to_status is required"
        return None, None
    to_status = body["to_status"]
    # An explicit null is refused, not read as "advance anyway".
    if not isinstance(to_status, str) or not to_status:
        return None, "to_status must be an order status"
    return to_status, None


@extend_schema(
    request=_FULFIL_REQUEST,
    parameters=[IDEMPOTENCY_PARAMETER],
    responses={
        200: _ORDER_TRANSITION,
        400: ERROR_ENVELOPE_REF,
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
@accepts_api_key("orders.fulfill")
@permission_classes([HasOrdersFulfill])
@idempotent_write
def admin_order_fulfill(request, order_id):
    """POST /api/v1/admin/orders/:id/fulfill — advance one step under the row
    lock, so concurrent calls cannot skip a step. ``to_status`` names the step
    the caller means, so a repeated call is refused instead of taking the next
    one; API keys must send it. Callers holding only ``orders.fulfill`` are
    scoped to the fulfilment queue, and an out-of-queue order gets the same 404
    as an unknown id."""
    to_status, invalid = _requested_status(request)
    if invalid:
        return Response({"error": invalid}, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        try:
            order = Order.objects.select_for_update().get(id=order_id)
        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found"}, status=status.HTTP_404_NOT_FOUND
            )

        if not _may_fulfil(request.user, order):
            return Response(
                {"error": "Order not found"}, status=status.HTTP_404_NOT_FOUND
            )

        target = ADMIN_FULFILMENT_NEXT.get(order.status)
        if target is None or not transition_allowed(order.status, target):
            allowed = ", ".join(sorted(ALLOWED_TRANSITIONS.get(order.status, set())))
            return Response(
                {
                    "error": f"Order cannot be fulfilled from status '{order.status}'",
                    "allowed": allowed,
                },
                status=status.HTTP_409_CONFLICT,
            )

        if to_status is not None and to_status != target:
            return Response(
                {
                    "error": f"Order cannot move to '{to_status}': it is "
                    f"'{order.status}' and its next step is '{target}'",
                    "status": order.status,
                    "next_status": target,
                },
                status=status.HTTP_409_CONFLICT,
            )

        # Shipped preconditions gate here too; the envelope exposes the
        # reasons at ``details.preconditions``.
        precondition_reasons = precondition_failures(order, target)
        if precondition_reasons:
            return Response(
                {
                    "error": f"Order cannot be fulfilled from status '{order.status}'",
                    "preconditions": precondition_reasons,
                },
                status=status.HTTP_409_CONFLICT,
            )

        previous_status = order.status
        order.status = target
        # Fulfilment dimension rides the transition in the SAME UPDATE: the
        # edge check sees the final tuple and no split row is ever persisted.
        order.fulfilment_status = fulfilment_for_status(target)
        order.save(update_fields=["status", "fulfilment_status", "updated_at"])
        # Audit row lands in the same transaction, so a rolled-back fulfil
        # leaves no phantom event.
        OrderStatusEvent.objects.create(
            order=order,
            from_status=previous_status,
            to_status=target,
            actor=request.user,
            trigger=TRIGGER_ADMIN_API_FULFIL,
        )
        # Side effects ride the same atomic block, after the audit row.
        notify_transition(order, previous_status, target)
        # Privileged-action record the admin surface would have written.
        log_api_action(
            request,
            order,
            CHANGE,
            f"Fulfilled via API: status moved to {target}.",
        )
        # #186: mirror to the AuditEvent ledger the audit page reads (same
        # transaction, so a rolled-back fulfil leaves no phantom event).
        AuditEvent.record(
            {
                "confirmed": "order.fulfilled",
                "shipped": AuditEvent.EventType.ORDER_SHIPPED,
                "delivered": AuditEvent.EventType.ORDER_DELIVERED,
            }.get(target, "order.fulfilled"),
            actor=request.user,
            order=order,
            detail={
                "from_status": previous_status,
                "to_status": target,
                "trigger": TRIGGER_ADMIN_API_FULFIL,
            },
            source=AuditEvent.Source.API,
        )

    return Response(
        {
            "message": f"Order status advanced to {target}",
            "order_id": order.id,
            "status": order.status,
        }
    )


@extend_schema(
    request=None,
    parameters=[IDEMPOTENCY_PARAMETER],
    responses={
        200: _ORDER_TRANSITION,
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
@accepts_api_key("orders.cancel")
@permission_classes([HasOrdersCancel])
@idempotent_write
def admin_order_cancel(request, order_id):
    """POST /api/v1/admin/orders/:id/cancel — cancel an unpaid order; only
    ``pending`` carries a cancel edge, so a paid order's money returns through
    the refund seam instead. Idempotent: a re-cancel is a no-op 200 with no
    second audit row, and ``cancelled_at`` is written once."""
    with transaction.atomic():
        try:
            order = Order.objects.select_for_update().get(id=order_id)
        except Order.DoesNotExist:
            return Response(
                {"error": "Order not found"}, status=status.HTTP_404_NOT_FOUND
            )

        if order.status == "cancelled":
            # The machine's self-transition: a replay, not a change.
            return Response(
                {
                    "message": "Order is already cancelled",
                    "order_id": order.id,
                    "status": order.status,
                }
            )

        # #166: a queued capture is charged money not yet applied (e.g.
        # recorded under maintenance); cancelling now would strand it with
        # no refund path, so refuse until the event settles or is refused.
        if order.has_queued_capture():
            return Response(
                {
                    "error": f"Order cannot be cancelled: a captured payment "
                    f"is queued against order '{order.status}' and has not "
                    f"been applied yet. Wait for the queued capture to "
                    f"settle, then cancel or refund as its outcome requires.",
                },
                status=status.HTTP_409_CONFLICT,
            )

        # task: T-20261210-006 — a pending order can still hold captured
        # money (a coupon-refused capture commits no sale but binds the
        # payment). Cancelling it here would report an unpaid cancellation
        # while the charge remains; route it to the refund seam instead,
        # under the same lock that read the payment dimension. A fully
        # refunded hold is outside CAPTURED_MONEY, so its cancellation
        # still proceeds.
        if (
            order.status == "pending"
            and order.payment_status in CAPTURED_MONEY_PAYMENT_STATUSES
        ):
            return Response(
                {
                    "error": f"Order cannot be cancelled as unpaid: payment "
                    f"'{order.payment_status}' is held against order "
                    f"'{order.status}'. Issue a refund instead "
                    f"(POST /api/v1/admin/orders/<id>/refund/).",
                },
                status=status.HTTP_409_CONFLICT,
            )

        # F3: a confirmed COD order is still unpaid (cod_pending), and the
        # refund seam refuses COD outright, so without this allowance it
        # could never be cancelled before dispatch. The machine table stays
        # status-only; the allowance is payment-conditional here.
        cod_unpaid_confirmed = (
            order.status == "confirmed"
            and order.payment_method == PAYMENT_METHOD_COD
            and order.payment_status == "cod_pending"
        )
        if not cod_unpaid_confirmed and not transition_allowed(
            order.status, "cancelled"
        ):
            return Response(
                {
                    "error": f"Order cannot be cancelled from status "
                    f"'{order.status}'. A paid order cannot be "
                    f"cancelled — issue a refund instead "
                    f"(POST /api/v1/admin/orders/<id>/refund/).",
                },
                status=status.HTTP_409_CONFLICT,
            )

        previous_status = order.status
        order.status = "cancelled"
        order.cancelled_at = order.cancelled_at or timezone.now()
        # Fulfilment dimension rides the cancel transition in the SAME UPDATE.
        order.fulfilment_status = fulfilment_for_status("cancelled")
        order.save(
            update_fields=["status", "cancelled_at", "fulfilment_status", "updated_at"]
        )
        # Audit row lands in this transaction; the replay above returns before
        # it, so a re-cancel never appends a second event.
        OrderStatusEvent.objects.create(
            order=order,
            from_status=previous_status,
            to_status="cancelled",
            actor=request.user,
            trigger=TRIGGER_ADMIN_API_CANCEL,
        )
        # Cancelled units return to available-to-sell now, not at the TTL
        # sweep; the replay above returns before this site.
        order.stock_reservations.filter(status=StockReservation.Status.ACTIVE).update(
            status=StockReservation.Status.RELEASED
        )
        # The replay returns before this site, so a re-cancel never notifies
        # twice.
        notify_transition(order, previous_status, "cancelled")
        log_api_action(request, order, CHANGE, "Cancelled via API.")
        # #186: mirror to the AuditEvent ledger the audit page reads. The
        # replay return above precedes this site, so a re-cancel appends
        # no second event (exactly once per cancellation).
        AuditEvent.record(
            AuditEvent.EventType.ORDER_CANCELLED,
            actor=request.user,
            order=order,
            detail={
                "from_status": previous_status,
                "to_status": "cancelled",
                "trigger": TRIGGER_ADMIN_API_CANCEL,
            },
            source=AuditEvent.Source.API,
        )

    if cod_unpaid_confirmed:
        # Best-effort: a carrier refusal never un-cancels, and a cancelled COD
        # order cannot collect. Runs after the outermost commit, which for a
        # keyed call is the idempotency transaction, so no lock waits on it.
        transaction.on_commit(lambda: _cancel_bookings(order), robust=True)

    return Response(
        {
            "message": "Order cancelled",
            "order_id": order.id,
            "status": order.status,
        }
    )
