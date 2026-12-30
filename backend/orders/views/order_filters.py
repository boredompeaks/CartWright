"""The query filters of the staff order list."""

from rest_framework import serializers

from ..models import Order
from ..state import (
    FULFILMENT_STATUS_CHOICES,
    PAYMENT_STATUS_CHOICES,
    STATUS_CHOICES,
)


class OrderFilters(serializers.Serializer):
    """Every filter given must match. A value that cannot match is refused, so a
    typo never reads as "there are none" and a blank never reads as "all"."""

    status = serializers.ChoiceField(choices=STATUS_CHOICES, required=False)
    payment_status = serializers.ChoiceField(
        choices=PAYMENT_STATUS_CHOICES, required=False
    )
    fulfilment_status = serializers.ChoiceField(
        choices=FULFILMENT_STATUS_CHOICES, required=False
    )
    created_after = serializers.DateTimeField(
        required=False,
        help_text="Created at or after this ISO 8601 time. Without an offset it is "
        "read in the server's time zone.",
    )
    created_before = serializers.DateTimeField(
        required=False,
        help_text="Created before this ISO 8601 time, not at it.",
    )
    q = serializers.CharField(
        required=False,
        max_length=Order._meta.get_field("order_number").max_length,
        help_text="Part of the order number, in any letter case.",
    )

    LOOKUPS = {
        "status": "status",
        "payment_status": "payment_status",
        "fulfilment_status": "fulfilment_status",
        "created_after": "created_at__gte",
        "created_before": "created_at__lt",
        "q": "order_number__icontains",
    }

    def validate(self, attrs):
        after, before = attrs.get("created_after"), attrs.get("created_before")
        if after and before and after >= before:
            raise serializers.ValidationError(
                {"created_before": ["must be later than created_after"]}
            )
        return attrs


def refuse_unknown(query_params, *others):
    """A misspelt filter would otherwise be ignored and return every order."""
    unknown = sorted(set(query_params) - set(OrderFilters.LOOKUPS) - set(others))
    if unknown:
        raise serializers.ValidationError(
            {name: ["is not a filter here"] for name in unknown}
        )


def filter_orders(orders, query_params):
    """``orders`` narrowed by the request's filters, or a 400."""
    repeated = [
        name for name in OrderFilters.LOOKUPS if len(query_params.getlist(name)) > 1
    ]
    if repeated:
        raise serializers.ValidationError(
            {name: ["may be given only once"] for name in repeated}
        )
    # A plain dict: from a QueryDict, DRF would drop a blank value unread.
    filters = OrderFilters(data=query_params.dict())
    filters.is_valid(raise_exception=True)
    return orders.filter(
        **{OrderFilters.LOOKUPS[name]: v for name, v in filters.validated_data.items()}
    )
