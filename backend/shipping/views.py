"""The storefront shipping estimate and the customer tracking read.

The estimate is anonymous by design (a guest needs the price before checkout)
and carries no customer data; tracking is the one shipping read with customer
data, so it answers for a credential.
"""

import json

from django.conf import settings
from django.utils.cache import patch_vary_headers
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
    inline_serializer,
)
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from config.openapi import ERROR_ENVELOPE_REF
from orders.checkout.pricing import quote_cod_total
from orders.serializers import money_string

from .lifecycle import append_carrier_scan
from .models import Shipment
from .pricing import ShippingUnavailable, shipping_options
from .provider import (
    ShippingProviderRefused,
    UnknownCarrierStatus,
    get_adapter_for_code,
)
from .serializers import ShipmentTrackingSerializer, ShippingOptionSerializer


class TrackingRateThrottle(ScopedRateThrottle):
    """The dedicated 'tracking' budget for the customer tracking read.

    The endpoint's credential is possession of the order number plus the guest
    token; the order number is enumerable, so the throttle bounds enumeration.
    """


class ShippingEstimateView(APIView):
    """Delivery options for a destination, priced server-side.

    Both fields are required rather than wildcarded so the answer matches what
    checkout will charge; resolving with only one could call a serviceable
    destination unserviceable.
    """

    permission_classes = [AllowAny]

    @property
    def throttle_scope(self):
        # Only the COD quote prices a cart; the plain estimate stays unthrottled.
        quoting = "cod" in self.request.query_params and settings.COD_ENABLED
        return "cart" if quoting else None

    @extend_schema(
        auth=[],
        parameters=[
            OpenApiParameter(
                name="state",
                type=str,
                location=OpenApiParameter.QUERY,
                required=True,
            ),
            OpenApiParameter(
                name="pincode",
                type=str,
                location=OpenApiParameter.QUERY,
                required=True,
            ),
            OpenApiParameter(
                name="cod",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Present: also quote cash on delivery for the "
                "caller's cart.",
            ),
            OpenApiParameter(
                name="shipping_method",
                type=str,
                location=OpenApiParameter.QUERY,
                description="The delivery option the COD quote prices.",
            ),
        ],
        responses={
            200: inline_serializer(
                name="ShippingEstimateResponse",
                fields={
                    "state": serializers.CharField(),
                    "pincode": serializers.CharField(),
                    "currency": serializers.CharField(),
                    "options": ShippingOptionSerializer(many=True, read_only=True),
                    "cod": inline_serializer(
                        name="CodQuote",
                        fields={"total": serializers.CharField()},
                        required=False,
                        allow_null=True,
                    ),
                },
            ),
            400: ERROR_ENVELOPE_REF,
        },
    )
    def get(self, request):
        region = (request.query_params.get("state") or "").strip()
        postal_code = (request.query_params.get("pincode") or "").strip()

        missing = [
            field
            for field, value in (("state", region), ("pincode", postal_code))
            if not value
        ]
        if missing:
            return Response(
                {
                    "error": (
                        f"{' and '.join(missing)} "
                        f"{'is' if len(missing) == 1 else 'are'} required "
                        "to estimate shipping"
                    )
                },
                status=400,
            )

        try:
            options = shipping_options(region=region, postal_code=postal_code)
        except ShippingUnavailable as exc:
            # Same refusal checkout gives: a 400 "we cannot deliver", never a
            # zero the storefront would render as free delivery.
            return Response({"error": str(exc)}, status=400)

        body = {
            "state": region,
            "pincode": postal_code,
            # Read from the same runtime config orders mint their currency
            # from, so a quoted rate and a charged order cannot differ.
            "currency": settings.DEFAULT_CURRENCY,
            "options": ShippingOptionSerializer(options, many=True).data,
        }
        if "cod" not in request.query_params:
            return Response(body)

        total = None
        if settings.COD_ENABLED:  # off: no cart pricing and no carrier call
            total = quote_cod_total(
                request,
                {
                    "state": region,
                    "pincode": postal_code,
                    "shipping_method": request.query_params.get("shipping_method"),
                },
            )
        body["cod"] = None if total is None else {"total": money_string(total)}
        response = Response(body)
        response["Cache-Control"] = "private, no-store"
        return response


# Same header B04 established: repeated not imported to avoid a two-way view
# dependency; ``tests_tracking.py`` pins the name and length cap.
GUEST_ORDER_TOKEN_HEADER = "X-Guest-Order-Token"
GUEST_TOKEN_MAX_LENGTH = 64


def _tracking_lookup_miss():
    """The one answer every tracking miss gets.

    Byte-identical for every failure, because any difference would turn the
    endpoint into an order-existence oracle; 404 rather than 403 because
    "forbidden" confirms the order is real.
    """
    return Response(
        {"error": "Shipment not found"},
        status=status.HTTP_404_NOT_FOUND,
    )


def _trackable_shipments(request, order_number):
    """Every parcel of ``order_number`` that ``request`` may see, as a list.

    Split shipments mean one order has many parcels, so a one-row answer would
    hide all but the newest; authorization is the account owner or possession
    of the stored guest token, never the order number itself.
    """
    if request.user.is_authenticated:
        owner = {"order__user": request.user}
    else:
        token = (request.headers.get(GUEST_ORDER_TOKEN_HEADER) or "").strip()
        if not token or len(token) > GUEST_TOKEN_MAX_LENGTH:
            return []
        owner = {"order__guest_token": token}

    # Oldest parcel first (newest-first is the admin's); select_related the
    # provider so ``tracking_url`` does not cost one query per parcel.
    return list(
        Shipment.objects.select_related("order", "provider")
        .prefetch_related("events")
        .filter(order__order_number=order_number, **owner)
        .order_by("created_at", "id")
    )


class ShipmentTrackingView(APIView):
    """GET /api/v1/store/shipping/track/<order_number>/ - your parcels.

    ``AllowAny`` is not unguarded: ``_trackable_shipments`` returns only
    parcels of an order the caller owns, and the dedicated throttle bounds
    order-number enumeration. The body is a list because an order may have
    split shipments.
    """

    permission_classes = [AllowAny]
    throttle_classes = [TrackingRateThrottle]
    throttle_scope = "tracking"

    def finalize_response(self, request, response, *args, **kwargs):
        """Stamp privacy headers on every answer, including the uniform miss.

        ``no-store`` keeps parcel data out of shared caches, and ``Vary`` on
        the guest credential stops a cache keyed only by URL serving one
        guest's parcels to another; both apply to 404/429 too.
        """
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        patch_vary_headers(response, (GUEST_ORDER_TOKEN_HEADER,))
        return response

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name=GUEST_ORDER_TOKEN_HEADER,
                type=str,
                location=OpenApiParameter.HEADER,
                required=False,
                description="Guest credential for an anonymous caller; an "
                "authenticated account owner needs no header.",
            )
        ],
        responses={
            200: inline_serializer(
                name="ShipmentTrackingResponse",
                fields={
                    "shipments": ShipmentTrackingSerializer(many=True, read_only=True),
                },
            ),
            404: ERROR_ENVELOPE_REF,
            429: ERROR_ENVELOPE_REF,
        },
    )
    def get(self, request, order_number):
        shipments = _trackable_shipments(request, order_number)
        if not shipments:
            # The credential decides WHETHER the list is empty, never what an
            # empty list looks like: every miss is one byte-identical answer.
            return _tracking_lookup_miss()
        return Response(
            {"shipments": ShipmentTrackingSerializer(shipments, many=True).data}
        )


class ShiprocketWebhookView(APIView):
    """POST /shipping/webhooks/shiprocket/ - carrier tracking callbacks.

    Anonymous by necessity (the carrier holds no store credential): the
    adapter's signature check inside ``post`` is the only credential, and
    ``authentication_classes`` stays empty so no session/CSRF machinery
    stands in front of it. Answers are bare status codes -- 403 for a bad
    signature (no writes), 404 for an AWB we never booked (no create, so a
    spoofed callback cannot mint parcels), 400 for an unreadable event,
    200 once the scan is recorded or recognised as a replay.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "webhook"

    @extend_schema(
        request=OpenApiTypes.OBJECT,
        auth=[],
        parameters=[
            OpenApiParameter(
                name="x-api-key",
                type=str,
                location=OpenApiParameter.HEADER,
                required=True,
                description="Shiprocket webhook security token; checked "
                "inside the handler, fails closed when unconfigured.",
            )
        ],
        responses={200: None, 400: None, 403: None, 404: None},
    )
    def post(self, request):
        adapter = get_adapter_for_code("shiprocket")
        if adapter is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if not adapter.verify_webhook_signature(request.body, request.headers):
            return Response(status=status.HTTP_403_FORBIDDEN)
        try:
            payload = json.loads(request.body or b"{}")
        except ValueError:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        try:
            event = adapter.parse_webhook(payload)
        except (UnknownCarrierStatus, ShippingProviderRefused, ValueError):
            return Response(status=status.HTTP_400_BAD_REQUEST)
        shipment = Shipment.objects.filter(
            tracking_number=event.awb, provider__code="shiprocket"
        ).first()
        if shipment is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        append_carrier_scan(shipment, event.scan)
        return Response(status=status.HTTP_200_OK)


class DelhiveryWebhookView(APIView):
    """POST /shipping/webhooks/delhivery/ - carrier tracking callbacks (F4).

    Mirrors ShiprocketWebhookView exactly: anonymous by necessity, the
    adapter's token check inside ``post`` is the only credential, answers
    are bare status codes (403 bad token/no writes, 404 unknown AWB/no
    create, 400 unreadable event, 200 recorded-or-replay), and the scan
    lands through ``append_carrier_scan`` (stepwise webhook-only guard).
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "webhook"

    @extend_schema(
        request=OpenApiTypes.OBJECT,
        auth=[],
        parameters=[
            OpenApiParameter(
                name="x-delhivery-token",
                type=str,
                location=OpenApiParameter.HEADER,
                required=True,
                description="Delhivery webhook token; checked inside the "
                "handler, fails closed when unconfigured.",
            )
        ],
        responses={200: None, 400: None, 403: None, 404: None},
    )
    def post(self, request):
        adapter = get_adapter_for_code("delhivery")
        if adapter is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if not adapter.verify_webhook_signature(request.body, request.headers):
            return Response(status=status.HTTP_403_FORBIDDEN)
        try:
            payload = json.loads(request.body or b"{}")
        except ValueError:
            return Response(status=status.HTTP_400_BAD_REQUEST)
        try:
            event = adapter.parse_webhook(payload)
        except (UnknownCarrierStatus, ShippingProviderRefused, ValueError):
            return Response(status=status.HTTP_400_BAD_REQUEST)
        shipment = Shipment.objects.filter(
            tracking_number=event.awb, provider__code="delhivery"
        ).first()
        if shipment is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        append_carrier_scan(shipment, event.scan)
        return Response(status=status.HTTP_200_OK)
