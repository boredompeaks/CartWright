from datetime import timedelta

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone

from accounts.fields import LegacyTolerantEncryptedCharField

# The messages live in a dependency-free leaf so the admin wiring can import
# them without importing models; these names stay re-exported for callers.
from accounts.mfa_messages import (  # noqa: F401
    MFA_CODE_INVALID,
    MFA_CODE_REQUIRED,
    MFA_ENROLLMENT_REQUIRED,
)
from common import totp
from common.models import AuditEvent
from common.roles import KEY_SCOPE_IMPLIES, KEY_SCOPES, UNSCOPED_KEY_SCOPES
from orders.locking import lock_user

MAX_FAILED_CODES = 5
CODE_LOCKOUT = timedelta(minutes=15)
MFA_LOCKED_EVENT = "auth.mfa_locked"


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
    # db_default: the previous release inserts rows without these during a deploy.
    failed_attempts = models.PositiveSmallIntegerField(default=0, db_default=0)
    locked_until = models.DateTimeField(null=True, blank=True)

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
        # No secret=self.secret — Fernet get_prep_value re-encrypts, so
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

    def consume_code(self, code):
        """The only door for a submitted code: return the matched counter, or
        None when it is wrong, already used, or the device is locked.
        """
        if code is None or code == "":
            return None
        counter = totp.verify_code(
            self.secret,
            code,
            at_time=totp.now(),
            last_used_counter=self.last_used_counter,
        )
        # durable: a caller's rollback must not be able to erase a counted failure.
        with transaction.atomic(durable=True):
            user = lock_user(self.user)
            row = type(self).objects.select_for_update().filter(pk=self.pk).first()
            now = timezone.now()
            # A secret rotated since `self` was read makes `counter` meaningless.
            if (
                row is None
                or row.secret != self.secret
                or (row.locked_until is not None and row.locked_until > now)
            ):
                return None
            matched = counter is not None and row.advance_watermark(counter)
            row.failed_attempts = 0 if matched else row.failed_attempts + 1
            row.locked_until = None
            if row.failed_attempts >= MAX_FAILED_CODES:
                row.failed_attempts = 0
                row.locked_until = now + CODE_LOCKOUT
                AuditEvent.record(MFA_LOCKED_EVENT, actor=user)
            row.save(update_fields=["failed_attempts", "locked_until"])
        if not matched:
            return None
        self.last_used_counter = counter
        return counter

    @classmethod
    def active_for(cls, user):
        """The one verification-eligible device for ``user``, or None."""
        return cls.objects.filter(
            user=user, enabled=True, confirmed_at__isnull=False
        ).first()


class ApiKey(models.Model):
    """A staff member's credential for scripts and integrations.

    Only the SHA-256 of the key is stored; ``prefix`` is what people and the
    audit trail call it by. The key has no authority of its own: it can do what
    both its scopes and its user's roles, read on every request, allow.
    """

    class Mode(models.TextChoices):
        LIVE = "live", "Live"
        TEST = "test", "Test"

    # Read by common.idempotency: a retrying client must name each action.
    requires_idempotency_key = True

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="api_keys",
    )
    name = models.CharField(max_length=60)
    prefix = models.CharField(max_length=16)
    digest = models.CharField(max_length=64, unique=True)
    # Null on a key from 1.0.0, which refuses a row that has a value.
    scopes = models.JSONField(null=True, blank=True)
    # Blank on a key from 1.0.0, which works in either mode.
    # db_default: the previous release inserts rows without these during a deploy.
    mode = models.CharField(
        max_length=4, choices=Mode.choices, blank=True, default="", db_default=""
    )
    # Per refund and per 24 hours, in ``refund_currency``; set with refunds.create.
    refund_limit = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    refund_daily_limit = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    refund_currency = models.CharField(
        max_length=3, blank=True, default="", db_default=""
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "API key"

    def __str__(self):
        return f"{self.name} ({self.prefix})"

    @property
    def granted_scopes(self) -> frozenset[str]:
        if self.scopes is None:
            return UNSCOPED_KEY_SCOPES
        if not isinstance(self.scopes, list):
            return frozenset()
        return frozenset(scope for scope in KEY_SCOPES if scope in self.scopes)

    @property
    def capabilities(self) -> frozenset[str]:
        """What the key itself allows; its user's roles must allow it too."""
        granted = self.granted_scopes
        implied = {
            capability
            for scope, capability in KEY_SCOPE_IMPLIES.items()
            if scope in granted
        }
        return granted | implied


class PendingEmailVerification(models.Model):
    """An account still awaiting its first email verification.

    A database trigger removes the row on any write that activates the account.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="pending_email_verification",
    )

    def __str__(self):
        return f"Pending verification for {self.user}"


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
        "products.product",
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

    def __str__(self):
        return f"{self.product.name} ({self.user})"
