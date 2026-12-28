from django.db import models

from .currency import default_currency
from .order import Order
from .order_item import OrderItem


class OrderTaxLineQuerySet(models.QuerySet):
    """Refuses the bulk writes that bypass ``save()``: the rows are append-only."""

    def update(self, **kwargs):
        raise TypeError("OrderTaxLine rows are append-only")

    def bulk_create(self, objs, *args, **kwargs):
        # update_conflicts turns an insert into an UPDATE; refuse it positionally
        # too (batch_size, ignore_conflicts, update_conflicts, update_fields,
        # unique_fields).
        positional_conflict = (
            (len(args) >= 3 and args[2])
            or (len(args) >= 4 and args[3])
            or (len(args) >= 5 and args[4])
        )
        if (
            positional_conflict
            or kwargs.get("update_conflicts")
            or kwargs.get("update_fields")
            or kwargs.get("unique_fields")
        ):
            raise TypeError("OrderTaxLine rows are append-only")
        return super().bulk_create(objs, *args, **kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        raise TypeError("OrderTaxLine rows are append-only")

    def delete(self):
        raise TypeError("OrderTaxLine rows are append-only")


class OrderTaxLine(models.Model):
    """One immutable tax component of an order, frozen at checkout.

    The authority for historical tax. NULL ``order_item`` is the shipping charge;
    ``rate`` is recorded even when nothing was charged.
    """

    objects = OrderTaxLineQuerySet.as_manager()

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="tax_lines")
    order_item = models.ForeignKey(
        OrderItem,
        on_delete=models.CASCADE,
        related_name="tax_lines",
        null=True,
        blank=True,
    )
    tax_kind = models.CharField(max_length=40)
    jurisdiction = models.CharField(max_length=40, blank=True, default="")
    rate = models.DecimalField(max_digits=6, decimal_places=3)
    taxable_base = models.DecimalField(max_digits=10, decimal_places=2)
    tax_amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default=default_currency)
    inclusive = models.BooleanField(default=True)
    reverse_charge = models.BooleanField(default=False)
    exemption_reason = models.CharField(max_length=200, blank=True, default="")
    tax_code = models.CharField(max_length=40, blank=True, default="")
    hsn_code = models.CharField(max_length=12, blank=True, default="")
    place_of_supply = models.CharField(max_length=64, blank=True, default="")
    customer_tax_id = models.CharField(max_length=64, blank=True, default="")
    policy_code = models.CharField(max_length=60)
    policy_version = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("id",)

    def save(self, *args, **kwargs):
        # Append-only: a pk means an update path that would rewrite history.
        if self.pk is not None:
            raise TypeError("OrderTaxLine rows are append-only")
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.order_id} {self.tax_kind} {self.tax_amount} ({self.policy_code})"
