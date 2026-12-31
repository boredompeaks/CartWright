from django.db import models


class Coupon(models.Model):
    # Carries NO merchandise discount: it waives the order's shipping charge.
    # A single symbol, so the choice value and the checkout comparison cannot
    # drift apart.
    FREE_SHIPPING = "free_shipping"

    DISCOUNT_TYPES = [
        ("percentage", "Percentage"),
        ("fixed", "Fixed Amount"),
        (FREE_SHIPPING, "Free Shipping"),
    ]

    code = models.CharField(max_length=50, unique=True)

    discount_type = models.CharField(max_length=20, choices=DISCOUNT_TYPES)

    discount_value = models.DecimalField(max_digits=10, decimal_places=2)

    minimum_order_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=0
    )

    maximum_discount = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )

    active = models.BooleanField(default=True)

    valid_from = models.DateTimeField()

    valid_until = models.DateTimeField()

    usage_limit = models.PositiveIntegerField(null=True, blank=True)

    used_count = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.code
