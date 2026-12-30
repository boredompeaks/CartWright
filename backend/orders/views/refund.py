"""Staff refund seam: reversing a captured payment in full or in part, plus the
customer's refund REQUEST. The admin writer moves only the payment dimension
(a refund is not a cancel); the request seam records the ask, never the money.
"""

from decimal import Decimal

from django.db import IntegrityError, transaction
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.api_key_auth import accepts_api_key
from accounts.api_keys import record_refusal
from common.idempotency import (
    IDEMPOTENCY_KEY_HEADER,
    IDEMPOTENCY_KEY_INVALID,
    IDEMPOTENCY_KEY_RULE,
    IDEMPOTENCY_KEY_SCHEMA,
    is_valid_idempotency_key,
)
from common.money import quantize_money
from common.permissions import HasRefundsCreate
from config.openapi import ERROR_ENVELOPE_REF, enum_ref_field

from ..models import Order, Refund, RefundRequest

# Same issuance core as the admin action: only transport lives here, so the two
# surfaces cannot drift.
from ..refunds import (
    RefundGatewayError,
    RefundGatewayRefused,
    RefundKeyLimit,
    RefundRefused,
    issue_refund,
)
from ..serializers import RefundRequestSerializer

# The refundable money set is the machine's own answer, never a literal.
from ..state import CAPTURED_MONEY_PAYMENT_STATUSES

REFUSAL_STATUS = {
    "invalid": status.HTTP_400_BAD_REQUEST,
    "not_found": status.HTTP_404_NOT_FOUND,
    "conflict": status.HTTP_409_CONFLICT,
}


def _object_body(data):
    """The write body as a dict, or ``{}`` when it is not a JSON object. A
    non-object body has no ``.get``, so reading one would 500 this money seam;
    inlined from ``cart.views`` to avoid an import cycle."""
    return data if isinstance(data, dict) else {}


def _refund_payload(refund):
    """The refund representation, built inline: one writer and its own callers,
    so a serializer would only name the same keys. Money stays Decimal for the
    renderer to stringify."""
    return {
        "id": refund.id,
        "amount": refund.amount,
        "kind": refund.kind,
        "status": refund.status,
        "reason": refund.reason,
        "gateway_refund_id": refund.gateway_refund_id,
        "actor_id": refund.actor_id,
        "created_at": refund.created_at,
    }


_REFUND_REQUEST = inline_serializer(
    name="AdminRefundRequest",
    fields={
        "amount": serializers.DecimalField(
            max_digits=10,
            decimal_places=2,
            required=False,
            allow_null=True,
            help_text="Amount to refund; null or omitted refunds the "
            "remaining refundable balance. Required with an API key.",
        ),
        "reason": serializers.CharField(
            help_text="Required: every refund names its operator reason."
        ),
    },
)
_REFUND_RECEIPT = inline_serializer(
    name="AdminRefundReceipt",
    fields={
        "message": serializers.CharField(),
        "order_id": serializers.IntegerField(),
        "status": enum_ref_field("OrderStatusEnum"),
        "payment_status": enum_ref_field("PaymentStatusEnum"),
        "refunded_total": serializers.DecimalField(max_digits=10, decimal_places=2),
        "refundable_remaining": serializers.DecimalField(
            max_digits=10, decimal_places=2
        ),
        "refund": inline_serializer(
            name="AdminRefundRow",
            fields={
                "id": serializers.IntegerField(),
                "amount": serializers.DecimalField(max_digits=10, decimal_places=2),
                "kind": serializers.ChoiceField(choices=Refund.Kind.choices),
                "status": serializers.ChoiceField(choices=Refund.Status.choices),
                "reason": serializers.CharField(),
                "gateway_refund_id": serializers.CharField(allow_null=True),
                "actor_id": serializers.IntegerField(allow_null=True),
                "created_at": serializers.DateTimeField(),
            },
        ),
    },
)


@extend_schema(
    request=_REFUND_REQUEST,
    parameters=[
        OpenApiParameter(
            name=IDEMPOTENCY_KEY_HEADER,
            type=IDEMPOTENCY_KEY_SCHEMA,
            location=OpenApiParameter.HEADER,
            required=True,
            description="Required, one per refund: "
            f"{IDEMPOTENCY_KEY_RULE}. A retry with the same amount and reason "
            "returns the refund it already produced; another amount or reason "
            "is refused (409). Omitting amount means the amount the key already "
            "has.",
        )
    ],
    responses={
        200: _REFUND_RECEIPT,
        201: _REFUND_RECEIPT,
        400: ERROR_ENVELOPE_REF,
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
        502: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
@accepts_api_key("refunds.create")
@permission_classes([HasRefundsCreate])
def admin_order_refund(request, order_id):
    """[R-1.14] POST /api/v1/admin/orders/:id/refund — refund a captured payment.

    Spec 1.14 makes a paid order refundable in full or in part, and the
    finance operator the one who reconciles payments and refunds ([1.31]), so
    authority is the ``refunds.create`` capability (finance/admin). That is
    the split spec 1.1 spells out: a catalogue manager must not be able to
    issue refunds, and neither can a support agent who may read and fulfil
    orders.

    Two-phase and serialized: the reservation transaction locks the Order row
    (this order's refund rows beside it, since they are the other half of the
    balance being spent), recomputes the balance, and commits the PENDING row
    before the gateway is called; the gateway call then runs outside every
    transaction and outside the lock. Settlement writes PROCESSED and the
    payment-dimension move in a short atomic block of its own, a definitive
    gateway refusal leaves the attempt as a committed FAILED row with its
    reservation released, and an ambiguous gateway outcome leaves it PENDING
    with its reservation held (never silently released).

    ``Idempotency-Key`` is REQUIRED: a missing/blank header is a 400 before
    any core call, because every refund attempt must name the operator action
    it belongs to. A keyed retry then collapses onto the refund it already
    produced (no second gateway call).

    The payment dimension moves to the choices orders.state already declares
    (``partially_refunded`` / ``refunded``) — this writer is their first
    writer, and no new choice was added for them.
    """
    body = _object_body(request.data)

    idempotency_key = request.headers.get(IDEMPOTENCY_KEY_HEADER) or ""

    if not idempotency_key.strip():
        return Response(
            {"error": "Idempotency-Key header is required"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not is_valid_idempotency_key(idempotency_key):
        return Response(
            {"error": IDEMPOTENCY_KEY_INVALID}, status=status.HTTP_400_BAD_REQUEST
        )

    try:
        receipt = issue_refund(
            request,
            order_id=order_id,
            amount=body.get("amount"),
            reason=body.get("reason") or "",
            idempotency_key=idempotency_key,
            source="API",
        )
    except RefundRefused as exc:
        if isinstance(exc, RefundKeyLimit):
            record_refusal(request.auth, "refund_limit", request)
        return Response({"error": exc.message}, status=REFUSAL_STATUS[exc.code])
    except RefundGatewayRefused:
        # T-20261118-007 (AUD-025): a definitive provider refusal is a
        # client-actionable rejection, not a gateway fault. The core has already
        # recorded the attempt FAILED with its reservation released, so the row
        # stays retryable in place; provider detail stays in the core log and
        # the caller gets the fact only.
        return Response(
            {
                "error": "The payment gateway refused this refund and no money "
                "moved. Retry with the same Idempotency-Key, amount and reason, "
                "or use a new key for a new refund."
            },
            status=status.HTTP_409_CONFLICT,
        )
    except RefundGatewayError:
        # Provider detail stays in the core's log; the caller gets the fact
        # only.
        return Response(
            {"error": "The payment gateway could not complete this refund"},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    if receipt.refund.status != Refund.Status.PROCESSED:
        # task: PR193-delta4 -- an unprocessed receipt is not a success.
        return Response(
            {"error": "The payment gateway could not complete this refund"},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    if receipt.replayed:
        return Response(
            {
                "message": "Refund already issued",
                "order_id": receipt.order.id,
                "status": receipt.order.status,
                "payment_status": receipt.order.payment_status,
                "refunded_total": Refund.refunded_total(receipt.order),
                "refundable_remaining": receipt.order.refundable_remaining,
                "refund": _refund_payload(receipt.refund),
            }
        )

    return Response(
        {
            "message": "Refund issued",
            "order_id": receipt.order.id,
            "status": receipt.order.status,
            "payment_status": receipt.order.payment_status,
            "refunded_total": Refund.refunded_total(receipt.order),
            "refundable_remaining": receipt.order.refundable_remaining,
            "refund": _refund_payload(receipt.refund),
        },
        status=status.HTTP_201_CREATED,
    )


# The refundable set comes from ``orders/state.py`` rather than a literal here,
# so this seam and the payment machine cannot drift.


def _refund_request_miss():
    """The one answer for an unknown order and a stranger's order: identical
    body and status, so the seam is not an order-existence oracle."""
    return Response(
        {"error": "Order not found"},
        status=status.HTTP_404_NOT_FOUND,
    )


def refund_request_amount(order, item_ids):
    """The money a filed request asks for, in 2 dp: empty ``items`` means the
    order's remaining refundable balance, otherwise the frozen ``subtotal`` sum
    of the named lines, plus their frozen tax when it is not already inside the
    price. Raises :class:`RefundRefused` when a named line is no longer on the
    order."""
    ids = list(dict.fromkeys(item_ids or []))
    if not ids:
        return quantize_money(order.refundable_remaining)
    lines = list(order.items.filter(pk__in=ids))
    if len(lines) != len(ids):
        raise RefundRefused(
            "This request names order items that are no longer on the order",
            code="invalid",
        )
    total = sum((line.subtotal for line in lines), Decimal("0.00"))
    if order.tax_amount:
        rows = order.tax_lines.filter(order_item_id__in=ids, inclusive=False)
        total += sum(row.tax_amount for row in rows)
    return quantize_money(total)


@extend_schema(
    request=RefundRequestSerializer,
    responses={
        201: RefundRequestSerializer,
        400: ERROR_ENVELOPE_REF,
        401: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def refund_request(request, order_id):
    """POST /api/v1/store/orders/:id/refund-request/ — the customer's ask, not the
    refund: no gateway call and no ``Refund`` row, so it never touches
    ``payment_status``. The lookup is ownership-scoped and locked, and a
    partial unique index bounds filings to one pending request per order."""
    with transaction.atomic():
        try:
            order = Order.objects.select_for_update().get(
                pk=order_id,
                user=request.user,
            )
        except Order.DoesNotExist:
            return _refund_request_miss()

        if order.payment_status not in CAPTURED_MONEY_PAYMENT_STATUSES:
            return Response(
                {"error": "Only a captured payment can be refunded"},
                status=status.HTTP_409_CONFLICT,
            )

        already_pending = RefundRequest.objects.filter(
            order=order,
            status=RefundRequest.Status.PENDING,
        ).exists()
        if already_pending:
            return Response(
                {"error": "This order already has a pending refund request"},
                status=status.HTTP_409_CONFLICT,
            )

        serializer = RefundRequestSerializer(
            data=request.data,
            context={"order": order},
        )
        serializer.is_valid(raise_exception=True)

        try:
            # Savepoint so a racing insert's IntegrityError becomes a 409
            # instead of a poisoned outer transaction.
            with transaction.atomic():
                instance = serializer.save(order=order, requester=request.user)
        except IntegrityError:
            return Response(
                {"error": "This order already has a pending refund request"},
                status=status.HTTP_409_CONFLICT,
            )

    return Response(
        RefundRequestSerializer(instance).data,
        status=status.HTTP_201_CREATED,
    )
