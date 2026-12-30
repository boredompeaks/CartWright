"""The query filters of the staff order list."""

import re

from rest_framework import serializers
from rest_framework.settings import api_settings

from ..models import Order
from ..state import (
    FULFILMENT_STATUS_CHOICES,
    PAYMENT_STATUS_CHOICES,
    STATUS_CHOICES,
)

# A time followed by a space and an offset: the "+" was decoded on the way in.
_SPACED_OFFSET = re.compile(r":\d{2}(\.\d+)? \d{2}(:?\d{2})?$")


class _FilterTime(serializers.DateTimeField):
    default_error_messages = {
        "spaced_offset": 'In a URL, write the "+" of a time offset as %2B.',
        "overflow": "Date is out of range. Use one nearer to today.",
    }

    def to_internal_value(self, value):
        if _SPACED_OFFSET.search(value):
            self.fail("spaced_offset")
        try:
            return super().to_internal_value(value)
        except OverflowError:
            # DRF lets a time with no offset overflow while localizing it.
            self.fail("overflow")


def _one_of(choices):
    allowed = ", ".join(value for value, _ in choices)
    message = f'"{{input}}" is not a valid choice. Use one of: {allowed}.'
    return serializers.ChoiceField(
        choices=choices, required=False, error_messages={"invalid_choice": message}
    )


class OrderFilters(serializers.Serializer):
    """Every filter given must match. A value that cannot match is refused, so a
    typo never reads as "there are none" and a blank never reads as "all"."""

    status = _one_of(STATUS_CHOICES)
    payment_status = _one_of(PAYMENT_STATUS_CHOICES)
    fulfilment_status = _one_of(FULFILMENT_STATUS_CHOICES)
    created_after = _FilterTime(
        required=False,
        help_text="Created at or after this ISO 8601 time. Without an offset it is "
        "read in the server's time zone.",
    )
    created_before = _FilterTime(
        required=False,
        help_text="Created before this ISO 8601 time, not at it.",
    )
    q = serializers.CharField(
        required=False,
        max_length=Order._meta.get_field("order_number").max_length,
        help_text="Part of the order number, in any letter case.",
        error_messages={"blank": "Give part of an order number, or leave q out."},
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


def refuse_unknown(query_params, *paging):
    """A misspelt filter would otherwise be ignored and return every order."""
    known = [*OrderFilters.LOOKUPS, *paging]
    unknown = sorted(
        set(query_params) - set(known) - {api_settings.URL_FORMAT_OVERRIDE}
    )
    if unknown:
        message = f"Unknown filter. Use one of: {', '.join(known)}."
        raise serializers.ValidationError({name: [message] for name in unknown})


def filter_orders(orders, query_params):
    """``orders`` narrowed by the request's filters, or a 400."""
    repeated = [
        name for name in OrderFilters.LOOKUPS if len(query_params.getlist(name)) > 1
    ]
    if repeated:
        raise serializers.ValidationError(
            {name: ["may be given only once; send one value"] for name in repeated}
        )
    # A plain dict: from a QueryDict, DRF would drop a blank value unread.
    filters = OrderFilters(data=query_params.dict())
    filters.is_valid(raise_exception=True)
    return orders.filter(
        **{OrderFilters.LOOKUPS[name]: v for name, v in filters.validated_data.items()}
    )
