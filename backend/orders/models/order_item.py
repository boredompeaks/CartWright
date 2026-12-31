from decimal import Decimal

from django.db import models

from products.models import Product, ProductVariant

from .currency import default_currency
from .order import Order


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")

    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True)

    # task: T-20261120-003 — nullable for historical lines during the
    # additive train; PROTECT so a sale's line can never lose its variant and
    # silently fall back to the product snapshot.
    variant = models.ForeignKey(
        ProductVariant,
        on_delete=models.PROTECT,
        related_name="order_items",
        null=True,
        blank=True,
    )

    product_name = models.CharField(max_length=200, default="")

    # Frozen identity snapshots, set once at checkout and never updated. No
    # variant-selection input exists yet, so ``sku`` snapshots empty and
    # ``variant_name`` mirrors the product name until a matched variant fills
    # both.
    sku = models.CharField(
        max_length=64,  # ProductVariant.sku width, so a later variant-matched
        default="",  # population source fits without another migration
    )

    variant_name = models.CharField(
        max_length=200,  # product_name width: it mirrors the product name
        default="",
    )

    price = models.DecimalField(max_digits=10, decimal_places=2)

    quantity = models.PositiveIntegerField()

    subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    # This line's total across its OrderTaxLine rows.
    tax_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        db_default=Decimal("0.00"),
    )

    # Denomination of price/subtotal, set once beside the amounts it labels.
    currency = models.CharField(
        max_length=3,  # ISO 4217 code width
        default=default_currency,
    )

    def __str__(self):
        return f"{self.product_name} x {self.quantity}"
