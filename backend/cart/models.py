from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from products.models import Product, ProductVariant


class Cart(models.Model):
    # A cart belongs to an account once the customer signs in, else to the
    # browser session; exactly one key is set. An adopted cart clears session_id,
    # so the cookie can never resolve back to the account cart after logout.
    session_id = models.CharField(max_length=100, unique=True, null=True, blank=True)

    # Nullable for guest carts; CASCADE so deleting an account leaves no
    # addressable cart.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="carts",
    )

    # The applied coupon is persistent cart state, so checkout can pick it up
    # when the payload posts no code; checkout re-validates it. SET_NULL drops
    # it from carts instead of stranding them on a dangling FK.
    coupon = models.ForeignKey(
        "orders.Coupon",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    # The order this cart checked out into, bound at order creation so a later
    # capture (even a gateway webhook with no session cookie) can find and empty
    # it. OneToOne, SET_NULL: deleting an order must never destroy cart rows.
    order = models.OneToOneField(
        "orders.Order",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cart",
    )

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Cart {self.id}"

    class Meta:
        constraints = [
            # One active cart per account. Partial on purpose: guest carts all
            # carry NULL and must stay unlimited, while two account carts would
            # fork the basket between requests.
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(user__isnull=False),
                name="unique_active_cart_per_user",
            )
        ]


class CartClaim(models.Model):
    """The units of one cart line that an order was placed with.

    A line is a stack, oldest units first: ``[start, stop)`` are the order's.
    Removals come off the top, a sign-in merge stacks the guest's units above
    the account's, and an empty range means nothing is left to take.
    """

    # No database constraints: neither orders nor cart lines are locked for this
    # bookkeeping, and code that does not know the table can still delete both.
    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.CASCADE,
        related_name="+",
        db_constraint=False,
    )
    line_id = models.BigIntegerField(db_index=True)
    start = models.PositiveIntegerField(default=0)
    stop = models.PositiveIntegerField()

    def __str__(self):
        return f"Order {self.order_id} claim on line {self.line_id}"


class PendingMerge(models.Model):
    """A guest cart signed in to ``user`` whose merge has yet to complete.

    While the row exists no one else can use the cart, so it outlives a deleted
    account.
    """

    cart_id = models.BigIntegerField(unique=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.DO_NOTHING,
        related_name="+",
        db_constraint=False,
    )

    def __str__(self):
        return f"Cart {self.cart_id} pending for user {self.user_id}"


class SaleCleanup(models.Model):
    """A sale whose units are still to be taken out of the cart."""

    order = models.OneToOneField(
        "orders.Order",
        on_delete=models.CASCADE,
        related_name="+",
        db_constraint=False,
    )
    # The carts tied to the sale when it was recorded; a later checkout may
    # relink them before the cleanup runs.
    cart_ids = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Sale cleanup for order {self.order_id}"


class CartItem(models.Model):
    cart = models.ForeignKey(Cart, on_delete=models.CASCADE, related_name="items")

    product = models.ForeignKey(Product, on_delete=models.CASCADE)

    # task: T-20261120-003 — nullable until the cart moves onto variants; a
    # line dies with the variant it points at, like the product FK beside it.
    variant = models.ForeignKey(
        ProductVariant,
        on_delete=models.CASCADE,
        related_name="cart_items",
        null=True,
        blank=True,
    )

    quantity = models.PositiveIntegerField(default=1)

    # When the customer added it: a sign-in merge carries it over, and sale
    # cleanup never takes a line added after the capture.
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    def __str__(self):
        return f"{self.product.name} x {self.quantity}"

    class Meta:
        # task: PR361 -- line order is the row id, not the heap order a bare FK
        # scan happens to return. A non-HOT UPDATE (the login merge adopting a
        # variant on a legacy line) relocates the tuple; id order keeps the row
        # in its id position, which is the documented contract. The old heap
        # order was accidental.
        ordering = ("id",)
        # One line per bought variant; NULL-variant legacy lines key on
        # (cart, product) alone, since NULLs never collide in a unique index.
        constraints = [
            models.UniqueConstraint(
                fields=["cart", "product"],
                condition=Q(variant__isnull=True),
                name="unique_cart_product_legacy",
            ),
            models.UniqueConstraint(
                fields=["cart", "product", "variant"],
                condition=Q(variant__isnull=False),
                name="unique_cart_product_variant",
            ),
        ]
