import secrets
import uuid

from django.core.validators import MaxValueValidator
from django.db import models
from django.utils import timezone

# The return window published when ``return_window_days`` is unset: a POLICY
# constant a merchant edits in the admin, not deployment config.
DEFAULT_RETURN_WINDOW_DAYS = 30

# Policy ceiling on a publishable window, enforced on the FIELD with
# MaxValueValidator so the form refuses it identically on every backend.
MAX_RETURN_WINDOW_DAYS = 3650

# The published value that means RETURNS ARE CLOSED (0), named because the
# model, the returns gate and the admin text must agree on it.
CLOSED_RETURN_WINDOW_DAYS = 0

# The storefront language tag: a merchant-facing choice, mirrored from
# ``LANGUAGE_CODE`` but deliberately not imported from it.
DEFAULT_SITE_LOCALE = "en-us"


class SiteSettings(models.Model):
    """Singleton store configuration, edited in the admin and served to the frontend via GET /api/v1/store/config/."""

    # Blank is a real state ("no override"): the storefront keeps its env
    # fallback.
    name = models.CharField(
        max_length=120,
        blank=True,
        default="",
        help_text=(
            "Store name shown by the storefront. Leave blank to use the "
            "frontend's configured name."
        ),
    )
    # Blank + null: no logo is valid, and NULL says so rather than an empty
    # string path needing special-casing on read.
    logo = models.ImageField(
        upload_to="branding/",
        blank=True,
        null=True,
        help_text="Store mark shown beside the name. Leave blank for none.",
    )
    locale = models.CharField(
        max_length=35,
        default=DEFAULT_SITE_LOCALE,
        help_text="BCP 47 language tag for the storefront, e.g. en-us.",
    )
    # Publishing the flag only; the storefront gating that acts on it lives
    # elsewhere.
    maintenance_mode = models.BooleanField(
        default=False,
        help_text="Publish the storefront maintenance flag.",
    )

    support_email = models.EmailField(blank=True, default="")
    support_phone = models.CharField(max_length=32, blank=True, default="")
    whatsapp_number = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="International digits only, no '+'. Leave blank to hide WhatsApp.",
    )
    whatsapp_message = models.CharField(
        max_length=200,
        blank=True,
        default="Hi! I have a question about a fragrance.",
        help_text="Pre-filled message for the WhatsApp deep link.",
    )
    instagram_url = models.URLField(blank=True, default="")
    # Three states: NULL = unset (resolves to ``DEFAULT_RETURN_WINDOW_DAYS``),
    # 0 = returns CLOSED, N > 0 = returns accepted for N days. NULL and 0 are
    # never folded together. The merchant text lives in the admin fieldset
    # description because editing ``help_text`` would write a migration.
    return_window_days = models.PositiveIntegerField(
        blank=True,
        null=True,
        default=None,
        validators=[MaxValueValidator(MAX_RETURN_WINDOW_DAYS)],
        help_text=(
            "Days a customer has to request a return, counted from delivery "
            "where the goods have arrived and from the order date otherwise. "
            f"Leave blank for the store default ({DEFAULT_RETURN_WINDOW_DAYS})."
        ),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Site settings"
        verbose_name_plural = "Site settings"

    def save(self, *args, **kwargs):
        self.pk = 1  # singleton
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def resolved_return_window_days(self):
        """The window the eligibility gate enforces, in days.

        NULL resolves to :data:`DEFAULT_RETURN_WINDOW_DAYS`; a published 0 (``CLOSED_RETURN_WINDOW_DAYS``) is returned as 0 and deliberately not defaulted, so the gate's closed branch stays reachable and the storefront is told the truth.
        """
        if self.return_window_days is None:
            return DEFAULT_RETURN_WINDOW_DAYS
        return self.return_window_days

    def returns_closed(self):
        """Whether this store has published ``CLOSED_RETURN_WINDOW_DAYS`` (0), refusing every return request.

        Compares the raw column with ``==``, never truthiness: 0 is falsy, and a falsy check would also fire on NULL, which is the unset case.
        """
        return self.return_window_days == CLOSED_RETURN_WINDOW_DAYS

    def __str__(self):
        return "Site settings"


def _new_deployment_salt():
    """64 lowercase hex chars (32 random bytes) for HMAC deployment ids."""
    return secrets.token_hex(32)


class DeploymentIdentity(models.Model):
    """Singleton deployment identity beside ``SiteSettings`` (ops app).

    Holds the persistent random ``deployment_salt`` (never serialised, never
    leaves the DB), the locally generated Ed25519 keypair used to sign
    air-gap compliance snapshots, telemetry cadence state, and the
    compliance-integrity failure flag. The public deployment id is
    ``HMAC-SHA256(key=salt_bytes, msg=system_identifier_hex)`` — see
    ``ops.entitlement.get_deployment_id`` — so the raw Postgres system
    identifier is never stored or exposed.
    """

    deployment_salt = models.CharField(
        max_length=128, default=_new_deployment_salt, editable=False
    )
    # Local snapshot signing key (PEM). Generated lazily by
    # ops.entitlement.ensure_snapshot_keypair; blank until first snapshot.
    snapshot_private_key = models.TextField(blank=True, default="", editable=False)
    snapshot_public_key = models.TextField(blank=True, default="", editable=False)
    integrity_failed = models.BooleanField(default=False, editable=False)
    integrity_reason = models.CharField(
        max_length=500, blank=True, default="", editable=False
    )
    telemetry_next_due_at = models.DateTimeField(null=True, blank=True)
    telemetry_last_sent_at = models.DateTimeField(null=True, blank=True)
    # Monotonic last-seen clock watermark: effective now is max(now, this),
    # so a system clock rollback can never extend exp or a grace window.
    clock_last_seen_at = models.DateTimeField(null=True, blank=True)
    # Durable first-seen timestamp per breach reason (JSON {reason: iso}),
    # so a restart never resets a 14-day grace window.
    breach_first_seen = models.JSONField(default=dict, blank=True)
    # Last period the beat queued. At rollover the closed period's final
    # payload is refreshed once (its last beat was partial); persisted so a
    # restart does not re-finalise or lose the finalisation.
    telemetry_enqueued_period = models.CharField(max_length=7, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Deployment identity"
        verbose_name_plural = "Deployment identity"

    def save(self, *args, **kwargs):
        self.pk = 1  # singleton, like SiteSettings
        if not self.deployment_salt:
            self.deployment_salt = _new_deployment_salt()
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _created = cls.objects.get_or_create(
            pk=1, defaults={"deployment_salt": _new_deployment_salt()}
        )
        return obj

    def mark_integrity_failed(self, reason):
        self.integrity_failed = True
        self.integrity_reason = (reason or "")[:500]
        self.save(update_fields=["integrity_failed", "integrity_reason", "updated_at"])

    def clear_integrity_failure(self):
        if not self.integrity_failed:
            return
        self.integrity_failed = False
        self.integrity_reason = ""
        self.save(update_fields=["integrity_failed", "integrity_reason", "updated_at"])

    def __str__(self):
        return "Deployment identity"


class NodeHeartbeat(models.Model):
    """Liveness row for one SERVING app node (web/gunicorn replica).

    Only serving roles are ever written here (see
    ``ops.entitlement.record_serving_heartbeat``): Celery workers and beat
    never record a row, so they can never be counted as extra seats.
    ``active_nodes`` for telemetry / seat-cap checks counts distinct
    serving rows seen inside the freshness window.
    """

    node_id = models.CharField(max_length=200, unique=True)
    role = models.CharField(max_length=32, default="web")
    last_seen_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Node heartbeat"
        verbose_name_plural = "Node heartbeats"

    def __str__(self):
        return f"{self.node_id} ({self.role})"


class TelemetryOutbox(models.Model):
    """Queued telemetry beat payloads awaiting POST (retry/outbox).

    A failed or unreachable telemetry endpoint must never break a request
    or a task: rows are flushed by ``ops.tasks.send_telemetry_beat`` with a
    5s timeout, network errors are swallowed and retried with backoff.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        DEAD = "dead", "Dead"

    # Dedupe identity: one row per (deployment_id, period). Blank on
    # hand-built rows (partial unique constraint exempts them).
    deployment_id = models.CharField(
        max_length=64, blank=True, default="", db_index=True
    )
    period = models.CharField(max_length=7, blank=True, default="", db_index=True)
    payload = models.JSONField()
    # Payload generation: replaced every time enqueue_telemetry refreshes this
    # row. A flusher conditions its acknowledgement on the generation it
    # POSTed, so an old ack can never mark a newer payload sent.
    generation = models.UUIDField(default=uuid.uuid4, editable=False)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True, db_index=True)
    last_error = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at", "id")
        verbose_name = "Telemetry outbox row"
        verbose_name_plural = "Telemetry outbox rows"
        constraints = [
            models.UniqueConstraint(
                fields=["deployment_id", "period"],
                condition=models.Q(period__gt=""),
                name="telemetry_outbox_dep_period_uidx",
            )
        ]

    def __str__(self):
        return f"TelemetryOutbox #{self.pk} ({self.status})"


class CurrencyRate(models.Model):
    """INR conversion rate for one currency, with its source timestamp.

    Refreshed by ``manage.py refresh_currency_rates`` from the configured
    live source; entitlement metering refuses to run without a fresh,
    positive rate (see ``ops.currency``), so a missing row can never meter
    zero GMV as compliant. Money configuration, never customer data.
    """

    currency = models.CharField(max_length=3, unique=True)
    # INR per ONE major unit of `currency` (e.g. 83.25 for USD).
    rate_to_inr = models.DecimalField(max_digits=20, decimal_places=10)
    as_of = models.DateTimeField()
    source = models.CharField(max_length=128, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Currency rate"
        verbose_name_plural = "Currency rates"

    def __str__(self):
        return f"{self.currency} -> INR {self.rate_to_inr} (as of {self.as_of})"


class SeatOverageNotice(models.Model):
    """Singleton cache of the last verified seat-overage notice.

    Cached at most 72 hours: ``expires_at`` is the earlier of the notice's
    own ``exp`` and ``cached_at + 72h``. Offline deployments replay the
    last unexpired cached notice (see ``ops.entitlement``).
    """

    payload = models.JSONField(null=True, blank=True)
    signature = models.CharField(max_length=512, blank=True, default="")
    cached_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Seat overage notice"
        verbose_name_plural = "Seat overage notice"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _created = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return "Seat overage notice"
