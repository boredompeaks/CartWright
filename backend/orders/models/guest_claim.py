import hashlib
from datetime import timedelta

from django.db import models
from django.db.models import F
from django.utils import timezone

from .order import Order


class GuestClaimCode(models.Model):
    """A one-time recovery code for a guest order whose token was lost (#82).

    The plaintext code leaves the server exactly once, in the recovery email
    to the order's ``guest_email``; only its SHA-256 hex digest is stored, so
    a database read never yields a usable code. Recovery supersedes every
    unconsumed code for the order, so at most one code is live at a time and
    ``attempts`` counts failed claims against that live code for the order.
    """

    # 30 minutes: long enough to read the email, short enough that a leaked
    # inbox window stays small.
    TTL = timedelta(minutes=30)

    # Failed presentations against the live code before it locks out; the
    # owner recovers a fresh code (recovery still needs their inbox).
    MAX_FAILED_ATTEMPTS = 5

    order = models.ForeignKey(
        Order,
        # CASCADE: a claim code is recovery state OF one order, with no
        # referent once that order is gone.
        on_delete=models.CASCADE,
        related_name="guest_claim_codes",
    )

    # SHA-256 hex (64 chars) of the emailed code; never the code itself.
    code_hash = models.CharField(max_length=64)

    expires_at = models.DateTimeField()

    # Set by a successful claim, and by a later recovery superseding this
    # code; either way the code can never be presented again.
    consumed_at = models.DateTimeField(null=True, blank=True)

    attempts = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")
        verbose_name = "guest claim code"
        verbose_name_plural = "guest claim codes"

    @staticmethod
    def hash_code(code):
        """The stored form of ``code``: its SHA-256 hex digest."""
        return hashlib.sha256(code.encode("utf-8")).hexdigest()

    @classmethod
    def expiry_from_now(cls, now=None):
        """The instant a code minted at ``now`` stops being claimable."""
        return (now or timezone.now()) + cls.TTL

    def consume(self, code_hash, now):
        """Atomically consume this code iff it is live and unlocked.

        One conditional UPDATE (the #152 watermark pattern): the row moves
        only while unconsumed, unexpired, matching ``code_hash`` and under
        the failed-attempt budget, so concurrent claims cannot both win.
        Returns True only for the caller that consumed it.
        """
        updated = (
            type(self)
            .objects.filter(
                pk=self.pk,
                code_hash=code_hash,
                consumed_at__isnull=True,
                expires_at__gt=now,
                attempts__lt=self.MAX_FAILED_ATTEMPTS,
            )
            .update(consumed_at=now)
        )
        if updated:
            self.consumed_at = now
        return bool(updated)

    def record_failed_attempt(self):
        """Atomically count one wrong presentation against this live code."""
        updated = (
            type(self)
            .objects.filter(pk=self.pk, consumed_at__isnull=True)
            .update(attempts=F("attempts") + 1)
        )
        if updated:
            self.attempts += 1
        return bool(updated)

    def __str__(self):
        # No digest and no code: this label lands in admin grids and logs.
        return f"Guest claim code #{self.pk} for order {self.order_id}"
