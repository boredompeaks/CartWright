from django.db.models import Manager, Prefetch, prefetch_related_objects
from rest_framework import serializers

from common.money import is_exact_minor_units, quantize_money

from .models import (
    Coupon,
    Order,
    OrderItem,
    RefundRequest,
    ReturnRequest,
    ReturnRequestLine,
)


class _CurrencyTaggedMoney:
    """A money amount paired with the currency of the row it was read from."""

    __slots__ = ("amount", "currency")

    def __init__(self, amount, currency):
        self.amount = amount
        self.currency = currency


def money_string(value, currency=None):
    """Render a money ``Decimal`` as the string the JSON wire carries.

    DRF's JSON renderer encodes a bare ``Decimal`` as a float, dropping the
    trailing zero, so every money value leaves through this one formatter while
    the stored column stays a ``Decimal``. ``currency`` is the denomination of
    the row being rendered: its minor-unit exponent decides the decimals (JPY
    ``"1000"``, KWD ``"1.020"``). Without one -- catalogue prices, the coupon
    preview, settings thresholds -- the historical 2-dp form is kept, which the
    boot gate makes exact for the store currency. A historical row that is
    fractional in its currency (0.60 JPY) has no exponent form that preserves
    it, so it too keeps the stored 2-dp form rather than being rounded into a
    number the row does not hold.
    """
    if currency is not None and not is_exact_minor_units(value, currency):
        currency = None
    return f"{quantize_money(value, currency):f}"


class MoneyField(serializers.DecimalField):
    """Read-only money field whose representation is :func:`money_string`.

    The currency is read from the row being rendered (``Order.currency`` /
    ``OrderItem.currency``), never from the store setting, so a historical
    JPY/KWD order keeps its own exponent in detail, list and nested
    representations. A value with no currency-bearing row (the coupon preview
    dict, an unbound field) falls back to the 2-dp form.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("max_digits", 10)
        kwargs.setdefault("decimal_places", 2)
        kwargs.setdefault("read_only", True)
        super().__init__(**kwargs)

    def get_attribute(self, instance):
        amount = super().get_attribute(instance)
        if amount is None:
            return None
        return _CurrencyTaggedMoney(amount, getattr(instance, "currency", None))

    def to_representation(self, value):
        if value is None:
            return None
        if isinstance(value, _CurrencyTaggedMoney):
            return money_string(value.amount, value.currency)
        # An unbound field rendered with a bare value has no row currency.
        return money_string(value)


class RowMoneyField(MoneyField):
    """Money denominated in its row's currency, for the published schema.

    The exponent map spans 0 (JPY) to 4 (CLF), so a row amount can carry up to
    four fractional digits on top of the eight integral ones the (10, 2)
    column allows. Declaring that here keeps the generated OpenAPI pattern
    admitting every string :class:`MoneyField` can emit; the store-currency
    coupon preview keeps the plain (10, 2) :class:`MoneyField`.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("max_digits", 12)
        kwargs.setdefault("decimal_places", 4)
        super().__init__(**kwargs)


class OrderItemSerializer(serializers.ModelSerializer):
    price = RowMoneyField()
    subtotal = RowMoneyField()
    tax_amount = RowMoneyField()

    class Meta:
        model = OrderItem

        fields = [
            "id",
            "product",
            "product_name",
            "sku",
            "variant_name",
            "price",
            "quantity",
            "subtotal",
            "tax_amount",
            "currency",
        ]

        read_only_fields = [
            "id",
            "product",
            "product_name",
            "sku",
            "variant_name",
            "price",
            "subtotal",
            "tax_amount",
            "currency",
        ]


class TaxComponentSerializer(serializers.Serializer):
    tax_kind = serializers.CharField(read_only=True)
    rate = serializers.CharField(read_only=True)
    amount = RowMoneyField()


class _OrderListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        orders = list(data.all() if isinstance(data, Manager) else data)
        # Only taxed orders read their snapshot, in one query for the page.
        prefetch_related_objects([o for o in orders if o.tax_amount], "tax_lines")
        return super().to_representation(orders)


class OrderSerializer(serializers.ModelSerializer):
    """The order read projection: the sequential ``id`` stays the internal key
    while ``order_number`` is the customer-facing reference.

    The guest token is a field only so the checkout 201 and the claim-code
    claim response (#82) can opt in through ``context["include_guest_token"]``
    — the two enumerated disclosure sites; a keyed replay never discloses it
    (SC-3.6 recovers a lost 201 through the emailed claim code instead), and
    every default-context read pops it, so a list, detail or admin
    representation never discloses the credential.
    """

    # task: T-20261120-006
    guest_token = serializers.CharField(read_only=True)
    items = OrderItemSerializer(many=True, read_only=True)
    coupon = serializers.StringRelatedField(read_only=True)
    # The option by its client-facing code, so the storefront never learns a row
    # id; read-only like the money it rides with.
    shipping_method = serializers.SlugRelatedField(
        slug_field="code",
        read_only=True,
    )
    discount_amount = RowMoneyField()
    total_amount = RowMoneyField()
    shipping_amount = RowMoneyField()
    tax_amount = RowMoneyField()
    # Not ``read_only``: the schema would then list a usually absent key as required.
    tax_components = TaxComponentSerializer(many=True, required=False)

    class Meta:
        model = Order
        list_serializer_class = _OrderListSerializer

        fields = [
            "id",
            "order_number",
            "user",
            # Identity is settled at checkout; empty on an account order.
            "guest_email",
            # The bearer credential, projected only by the minting 201 below.
            "guest_token",
            "full_name",
            "phone",
            "address",
            "city",
            "state",
            "pincode",
            "status",
            # Lifecycle dimensions beside the legacy ``status``; read-only.
            "payment_status",
            "fulfilment_status",
            "payment_method",
            "coupon",
            "discount_amount",
            "total_amount",
            # The amount is the money record and stays as priced even if the
            # method is retired; null method means a real zero charge.
            "shipping_method",
            "shipping_amount",
            # Frozen tax snapshot copies: read-only, additive fields.
            "tax_amount",
            "tax_inclusive",
            # Present only when the order carries tax.
            "tax_components",
            # Frozen label: a hard-deleted ShippingMethod nulls the method but
            # this still names what the customer bought.
            "shipping_method_code",
            "currency",
            "items",
            "created_at",
            "updated_at",
            # Read-only: a client can never claim an event happened.
            "paid_at",
            "fulfilled_at",
            "shipped_at",
            "delivered_at",
            "cancelled_at",
            "refunded_at",
        ]

        read_only_fields = [
            "id",
            "order_number",
            "user",
            "guest_email",
            "status",
            "payment_status",
            "fulfilment_status",
            "payment_method",
            "coupon",
            "discount_amount",
            "total_amount",
            "shipping_method",
            "shipping_amount",
            "tax_amount",
            "tax_inclusive",
            "shipping_method_code",
            "currency",
            "items",
            "created_at",
            "updated_at",
            "paid_at",
            "fulfilled_at",
            "shipped_at",
            "delivered_at",
            "cancelled_at",
            "refunded_at",
        ]

    # task: T-20261120-006
    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not instance.tax_amount:
            data.pop("tax_components", None)
        if not self.context.get("include_guest_token"):
            data.pop("guest_token", None)
        return data


def with_order_read_relations(orders):
    """Load what :class:`OrderSerializer` reads in a fixed number of queries."""
    return orders.select_related("coupon", "shipping_method").prefetch_related(
        Prefetch("items", queryset=OrderItem.objects.order_by("id"))
    )


class CouponPreviewSerializer(serializers.Serializer):
    """The public coupon preview body.

    Projects the view's ``Decimal`` figures to the wire's 2-dp strings, so the
    preview and the checkout order cannot spell money differently.
    """

    coupon = serializers.CharField(read_only=True)
    subtotal = MoneyField()
    discount = MoneyField()
    final_total = MoneyField()


class ReturnRequestLineSerializer(serializers.ModelSerializer):
    """One returned line: which order item, and how many of it came back."""

    class Meta:
        model = ReturnRequestLine
        fields = [
            "id",
            "order_item",
            "quantity_returned",
            "created_at",
        ]
        read_only_fields = fields


class ReturnRequestSerializer(serializers.ModelSerializer):
    """The single customer-facing projection of a return request (list, detail,
    and create confirmation).

    The order FK and money fields are deliberately omitted, and every field
    is read-only, so ownership stays server-side and a client can never
    write a status or reason. ``refund`` is the one link the customer needs
    after approval: the refund row the lifecycle issued, if any. ``lines``
    is empty for a legacy return filed before quantities were recorded -
    an explicit empty list, never an implied full return.
    """

    order_number = serializers.CharField(source="order.order_number", read_only=True)
    lines = ReturnRequestLineSerializer(many=True, read_only=True)

    class Meta:
        model = ReturnRequest
        fields = [
            "id",
            "order_number",
            "status",
            "refund",
            "reason_code",
            "reason_note",
            "lines",
            "delivered_at",
            "received_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class RefundRequestSerializer(serializers.ModelSerializer):
    """The customer-facing refund-request projection, used both to validate the
    POST body and to render the 201.

    Explicit fields, never ``'__all__'``, with ``order``/``requester``/``status``
    read-only server-side facts; ``items`` is a ListField so a malformed body is
    a 400 rather than unvalidated JSON.
    """

    order_number = serializers.CharField(source="order.order_number", read_only=True)
    reason = serializers.CharField(trim_whitespace=True, allow_blank=False)
    items = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        allow_empty=True,
    )

    class Meta:
        model = RefundRequest
        fields = [
            "id",
            "order",
            "order_number",
            "requester",
            "reason",
            "items",
            "status",
            "decided_at",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "order",
            "order_number",
            "requester",
            "status",
            "decided_at",
            "created_at",
        ]

    def validate_items(self, value):
        """Every supplied id must be a line of the order being refunded."""
        order = self.context.get("order")
        if order is None:
            return value
        supplied = list(dict.fromkeys(value))
        owned = set(order.items.filter(pk__in=supplied).values_list("id", flat=True))
        if any(item_id not in owned for item_id in supplied):
            raise serializers.ValidationError("Every item must belong to this order")
        return supplied


class CouponSerializer(serializers.ModelSerializer):
    class Meta:
        model = Coupon

        fields = [
            "id",
            "code",
            "discount_type",
            "discount_value",
            "minimum_order_amount",
            "maximum_discount",
            "active",
            "valid_from",
            "valid_until",
            "usage_limit",
            "used_count",
        ]
