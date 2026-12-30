"""Shipping serializers for the public estimate and the tracking read.

The rate table is staff configuration with no customer-facing write API, and
the amount rides as a decimal string so a JSON double cannot change the price.
"""

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from config.openapi import enum_ref_field

from .models import Shipment, ShipmentEvent


class ShippingOptionSerializer(serializers.Serializer):
    """One delivery option and its price."""

    method = serializers.SlugField(source="method_code")
    name = serializers.CharField(source="method_name")
    amount = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
    )
    free_shipping = serializers.BooleanField()


class ShipmentEventSerializer(serializers.ModelSerializer):
    """One tracking step."""

    # Warehouse notes and the staff actor are deliberately absent.

    status = enum_ref_field("ShipmentTrackingStatusEnum", source="to_status")
    occurred_at = serializers.DateTimeField(source="created_at")

    class Meta:
        model = ShipmentEvent
        fields = ["status", "occurred_at"]


class ShipmentTrackingSerializer(serializers.ModelSerializer):
    """One parcel."""

    # No address, recipient, money or internal_note; all fields read-only.

    order_number = serializers.CharField(source="order.order_number", read_only=True)
    provider = serializers.SerializerMethodField()
    tracking_url = serializers.CharField(read_only=True, allow_null=True)
    events = ShipmentEventSerializer(many=True, read_only=True)

    @extend_schema_field({"type": "string", "nullable": True})
    def get_provider(self, obj):
        """The provider's slug code, or ``None`` when the parcel is unlinked.

        A method field rather than ``source="provider.code"`` because DRF
        resolves a dotted source eagerly and would raise on the legitimate
        ``None``.
        """
        return obj.provider.code if obj.provider_id else None

    class Meta:
        model = Shipment
        fields = [
            "order_number",
            "status",
            "carrier",
            "provider",
            "tracking_number",
            "tracking_url",
            "estimated_delivery",
            "events",
        ]
        read_only_fields = fields
