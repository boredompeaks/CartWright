from django.conf import settings
from django.db import models

from accounts.fields import LegacyTolerantEncryptedCharField

# User-facing MFA messages, shared by the staff API and the admin login form so
# both enforcement surfaces speak with one voice.
MFA_ENROLLMENT_REQUIRED = (
    "Multi-factor authentication is mandatory for this account. "
    "Enroll a device at /api/accounts/mfa/setup/ before signing in."
)
MFA_CODE_REQUIRED = "Enter your authentication code."
MFA_CODE_INVALID = "Invalid or expired authentication code."


class TOTPDevice(models.Model):
    """One RFC 6238 TOTP secret per user; it counts only when ``enabled`` and
    ``confirmed_at`` are set, and ``secret`` leaves the server once at enrollment.

    ``trusted_until`` is the explicit "trust this device" opt-in and never stands
    in for a code.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="totp_device",
    )
    # base32, unpadded (32 chars for the 20-byte secrets common.totp mints),
    # Fernet-encrypted at rest: max_length is the ciphertext (~120 chars).
    secret = LegacyTolerantEncryptedCharField(max_length=255)
    enabled = models.BooleanField(default=False)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # RFC 6238 §5.2 replay guard: codes at or below this counter never verify again.
    last_used_counter = models.BigIntegerField(null=True, blank=True)
    # NULL = never trusted = challenged every login.
    trusted_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "TOTP device"
        verbose_name_plural = "TOTP devices"

    def __str__(self):
        return f"TOTP device for {self.user}"

    def advance_watermark(self, counter):
        """Atomically consume `counter` iff it beats the stored watermark.

        One conditional UPDATE, so concurrent callers cannot both succeed;
        returns True only for the caller that advanced it.
        """
        # #61: no secret=self.secret — Fernet get_prep_value re-encrypts, so
        # exact-secret lookup never matches; rotation resets the watermark.
        updated = (
            type(self)
            .objects.filter(pk=self.pk)
            .filter(
                models.Q(last_used_counter__isnull=True)
                | models.Q(last_used_counter__lt=counter)
            )
            .update(last_used_counter=counter)
        )
        if updated:
            self.last_used_counter = counter
        return bool(updated)

    @classmethod
    def active_for(cls, user):
        """The one verification-eligible device for ``user``, or None."""
        return cls.objects.filter(
            user=user, enabled=True, confirmed_at__isnull=False
        ).first()


class Address(models.Model):
    """A saved delivery address owned by exactly one customer.

    Every read/write is filtered by ``user``, so a foreign id is indistinguishable
    from a missing one (uniform 404); the per-user default is a view-level
    invariant maintained inside one transaction
    (``accounts.views._lock_user_addresses``).
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="addresses",
    )
    label = models.CharField(max_length=40, blank=True)
    line1 = models.CharField(max_length=255)
    line2 = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100)
    state = models.CharField(max_length=100, blank=True)
    postal_code = models.CharField(max_length=20)
    country = models.CharField(max_length=100)
    phone = models.CharField(max_length=32, blank=True)
    is_default = models.BooleanField(default=False)

    class Meta:
        ordering = ["-is_default", "id"]

    def __str__(self):
        return f"{self.label or self.line1} ({self.user})"


class WishlistItem(models.Model):
    """One product an authenticated user has wishlisted (F8, auth-only v1).

    Product-scoped, deliberately not variant-scoped: a wishlist entry tracks
    interest in a product (whose serializer already nests its active
    variants), unlike a cart line which buys a specific variant. The row is
    retained when the product is delisted; the list view excludes delisted
    products while the owner can still remove the retained row.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="wishlist_items",
    )
    product = models.ForeignKey(
        "products.products",
        on_delete=models.CASCADE,
        related_name="wishlist_items",
    )
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["added_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "product"],
                name="uniq_user_product_wishlist",
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "product"],
                name="wishlist_user_product_idx",
            ),
        ]

    def __str__(self):
        return f"{self.product.name} ({self.user})"
