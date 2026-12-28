from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q, Sum

from .order import Order
from .order_item import OrderItem
from .refund import Refund


class ReturnStatus(models.TextChoices):
    """Module level so the transition table and partial index can use it."""

    REQUESTED = "requested", "Requested"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"
    RECEIVED = "received", "Received"
    INSPECTED = "inspected", "Inspected"
    CLOSED = "closed", "Closed"


RETURN_STATUS_CHOICES = ReturnStatus.choices

# The legal edges: ``requested`` is the only branching point, and "rejected" is
# a decision rather than a stage - a rejected request never becomes a return
# that arrived.
RETURN_ALLOWED_TRANSITIONS = {
    ReturnStatus.REQUESTED: {ReturnStatus.APPROVED, ReturnStatus.REJECTED},
    ReturnStatus.APPROVED: {ReturnStatus.RECEIVED},
    ReturnStatus.RECEIVED: {ReturnStatus.INSPECTED},
    ReturnStatus.INSPECTED: {ReturnStatus.CLOSED},
    ReturnStatus.REJECTED: set(),
    ReturnStatus.CLOSED: set(),
}


def return_transition_allowed(old_status, new_status):
    """Like ``orders.state.transition_allowed``, for the return machine."""
    return new_status == old_status or new_status in RETURN_ALLOWED_TRANSITIONS.get(
        old_status, set()
    )


# A customer may hold only ONE of these per order, enforced by the partial
# unique constraint below; a closed or rejected request releases the order.
RETURN_OPEN_STATUSES = (
    ReturnStatus.REQUESTED,
    ReturnStatus.APPROVED,
    ReturnStatus.RECEIVED,
    ReturnStatus.INSPECTED,
)


def _allowed_from(status):
    """The allowed next statuses as text, shared by model and admin errors."""
    allowed = ", ".join(sorted(RETURN_ALLOWED_TRANSITIONS.get(status, set())))
    return allowed or "nothing"


def _reject_oversized_value(model, field_name, value):
    """Refuse a string wider than its column (SQLite would accept it)."""
    max_length = getattr(model._meta.get_field(field_name), "max_length", None)
    if max_length is None or not isinstance(value, str):
        return
    if len(value) > max_length:
        raise ValueError(
            f"{model.__name__}.{field_name} must be at most {max_length} characters"
        )


def _reject_oversized_return_values(instance):
    """Width-check every bounded column."""
    for field in type(instance)._meta.concrete_fields:
        if not isinstance(field, models.CharField):
            continue
        _reject_oversized_value(
            type(instance), field.name, getattr(instance, field.attname)
        )


class ReturnRequestQuerySet(models.QuerySet):
    """Refuse status moves through bulk writes.

    ``bulk_create()`` is not width-checked.
    """

    def update(self, **kwargs):
        if "status" in kwargs:
            raise ValueError(
                "ReturnRequest.status is moved only through the admin change "
                "form, which checks the return machine first; a bulk update "
                "cannot."
            )
        for stamp in ("delivered_at", "received_at"):
            if stamp in kwargs:
                raise ValueError(
                    f"ReturnRequest.{stamp} is immutable once set and is "
                    "stamped only by the return lifecycle; a bulk update "
                    "cannot write it."
                )
        # The width gate rides here too: a bulk update writes straight to the
        # column.
        for field_name, value in kwargs.items():
            _reject_oversized_value(ReturnRequest, field_name, value)
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        """Same refusals as ``update``, raised before Django opens a transaction."""
        fields = list(fields)
        if "status" in fields:
            raise ValueError(
                "ReturnRequest.status is moved only through the admin change "
                "form, which checks the return machine first; a bulk update "
                "cannot."
            )
        for stamp in ("delivered_at", "received_at"):
            if stamp in fields:
                raise ValueError(
                    f"ReturnRequest.{stamp} is immutable once set and is "
                    "stamped only by the return lifecycle; a bulk update "
                    "cannot write it."
                )
        for obj in objs:
            for field_name in fields:
                _reject_oversized_value(
                    ReturnRequest, field_name, getattr(obj, field_name)
                )
        return super().bulk_update(objs, fields, batch_size=batch_size)


class ReturnRequest(models.Model):
    """A customer's ask to return an order.

    Filing moves no money; approval refunds through :mod:`orders.returns`.
    """

    class ReasonCode(models.TextChoices):
        # A code from a bounded vocabulary, not free text: codes are what staff
        # filter and report on; ``reason_note`` carries the customer's words.
        DAMAGED = "damaged", "Damaged in transit"
        DEFECTIVE = "defective", "Defective product"
        WRONG_ITEM = "wrong_item", "Wrong item received"
        NOT_AS_DESCRIBED = "not_as_described", "Not as described"
        CHANGED_MIND = "changed_mind", "Changed mind"

    # The module-level vocabulary, aliased so callers reach it the same way as
    # ``Shipment.Status`` and ``Refund.Status``.
    Status = ReturnStatus

    order = models.ForeignKey(
        Order,
        # CASCADE: a return request is a record OF one order, with no referent
        # once that order is gone.
        on_delete=models.CASCADE,
        related_name="return_requests",
    )

    # The refund issued on approval; NULL until then and for uncaptured orders.
    refund = models.ForeignKey(
        Refund,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="return_requests",
    )

    status = models.CharField(
        # Width is enforced at every write boundary below because SQLite
        # would not.
        max_length=20,
        choices=RETURN_STATUS_CHOICES,
        default="requested",
    )

    reason_code = models.CharField(
        max_length=30,
        choices=ReasonCode.choices,
    )

    # TextField: the customer's own words have no honest bound, so there is no
    # width to enforce (the same reason ``Order.address`` is unbounded).
    reason_note = models.TextField(
        blank=True,
        default="",
    )

    # delivered_at snapshots the order's delivery time at filing (anchors the
    # return window); received_at is the warehouse receipt. Each written once.
    delivered_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "-id")
        verbose_name = "return request"
        verbose_name_plural = "return requests"
        constraints = [
            # One open request per order, enforced by the database.
            models.UniqueConstraint(
                fields=["order"],
                condition=Q(status__in=RETURN_OPEN_STATUSES),
                name="orders_returnrequest_open_uidx",
            ),
        ]

    objects = ReturnRequestQuerySet.as_manager()

    def save(self, *args, **kwargs):
        """Backstop for width and status-edge rules on direct ORM writes."""
        _reject_oversized_return_values(self)
        if self._state.adding:
            # PR182-delta1: stamps are lifecycle-written; a stamp carried by
            # an unsaved row is a forgery, not the filing snapshot.
            for stamp in ("delivered_at", "received_at"):
                if getattr(self, stamp) is not None:
                    raise ValueError(
                        f"ReturnRequest.{stamp} is stamped only by the return "
                        "lifecycle; refusing to set it on creation."
                    )
        if self.pk is None and self.delivered_at is None and self.order_id is not None:
            # Snapshot the order's delivery instant at filing. Only ever
            # fills a NULL at creation, so a later order delivery cannot
            # rewrite a return already filed against undelivered goods.
            delivered = (
                type(self.order)
                ._default_manager.filter(pk=self.order_id)
                .values_list("delivered_at", flat=True)
                .first()
            )
            if delivered is not None:
                self.delivered_at = delivered
        if self.pk is not None:
            stored_row = (
                type(self)
                ._default_manager.filter(pk=self.pk)
                .values_list("status", "delivered_at", "received_at")
                .first()
            )
            if stored_row is not None:
                stored, stored_delivered, stored_received = stored_row
                for stamp, committed in (
                    ("delivered_at", stored_delivered),
                    ("received_at", stored_received),
                ):
                    if committed is not None and getattr(self, stamp) != committed:
                        raise ValueError(
                            f"ReturnRequest.{stamp} is immutable once set "
                            f"({committed!r}); refusing to rewrite it."
                        )
                if not return_transition_allowed(stored, self.status):
                    raise ValueError(
                        f"ReturnRequest #{self.pk} cannot move from '{stored}' to "
                        f"'{self.status}'. Allowed from '{stored}': "
                        f"{_allowed_from(stored)}."
                    )
        return super().save(*args, **kwargs)

    @property
    def is_open(self):
        """Whether this request is still being worked (see RETURN_OPEN_STATUSES)."""
        return self.status in RETURN_OPEN_STATUSES

    def __str__(self):
        # No `order` traversal: this renders per row in the admin grid, the CSV
        # export and LogEntry.
        return f"Return request #{self.pk} ({self.status})"


def _validate_return_line(line):
    """Backstop for direct ORM writes: right order, positive, within ordered."""

    def refuse(message):
        raise ValueError(message)

    if not line.quantity_returned or line.quantity_returned < 1:
        refuse("quantity_returned must be at least 1")
    order_item = line.order_item
    return_request = line.return_request
    if order_item.order_id != return_request.order_id:
        refuse("order_item does not belong to the return request's order")
    if line.quantity_returned > order_item.quantity:
        refuse(
            f"quantity_returned ({line.quantity_returned}) exceeds the "
            f"ordered quantity ({order_item.quantity}) for this line"
        )
    # PR182-delta1: lock the order row (the API path locks it first) so
    # direct ORM writers serialise on the same row before this probe.
    with transaction.atomic():
        Order.objects.select_for_update().filter(pk=order_item.order_id).values_list(
            "pk", flat=True
        ).first()
        others = ReturnRequestLine.objects.filter(order_item_id=order_item.pk).exclude(
            return_request__status=ReturnStatus.REJECTED
        )
        if line.pk is not None:
            others = others.exclude(pk=line.pk)
        already_returned = (
            others.aggregate(total=Sum("quantity_returned"))["total"] or 0
        )
        if already_returned + line.quantity_returned > order_item.quantity:
            refuse(
                f"cumulative quantity_returned ({already_returned + line.quantity_returned}) "
                f"exceeds the ordered quantity ({order_item.quantity}) for this line"
            )


class ReturnRequestLine(models.Model):
    """A returned quantity of one order line; moves no money or stock."""

    return_request = models.ForeignKey(
        ReturnRequest,
        # CASCADE: a line is a record OF one request, with no referent
        # once that request is gone.
        on_delete=models.CASCADE,
        related_name="lines",
    )

    order_item = models.ForeignKey(
        OrderItem,
        # PROTECT: a sale's line must not vanish under a recorded return
        # (the same reason OrderItem.variant is PROTECT).
        on_delete=models.PROTECT,
        related_name="return_lines",
    )

    quantity_returned = models.PositiveIntegerField()

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("id",)
        verbose_name = "return request line"
        verbose_name_plural = "return request lines"
        constraints = [
            models.UniqueConstraint(
                fields=["return_request", "order_item"],
                name="orders_returnline_req_item_uidx",
            ),
            models.CheckConstraint(
                condition=Q(quantity_returned__gte=1),
                name="orders_returnline_qty_ck",
            ),
        ]

    def clean(self):
        super().clean()
        try:
            _validate_return_line(self)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

    def save(self, *args, **kwargs):
        # PR182-delta1: hold the validation lock through the insert.
        with transaction.atomic():
            _validate_return_line(self)
            return super().save(*args, **kwargs)

    def __str__(self):
        return (
            f"Return line #{self.pk}: {self.quantity_returned} of "
            f"order item #{self.order_item_id}"
        )
