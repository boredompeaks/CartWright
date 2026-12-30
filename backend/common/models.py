"""Append-only business-event audit ledger and the notification outbox.

Each is written inside the same transaction as the side effect it records, so trail
and effect commit or roll back together.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from common.audit_sanitize import clean_audit_payload
from common.middleware import (
    NO_REQUEST_ID,
    REQUEST_ID_MAX_LENGTH,
    current_request_id,
)
from common.notification_registry import AuditCategory, category_for_event
from common.querysets import AppendOnlyQuerySet

# Dedicated channel (not __name__) so log tooling can route the trail; pinned
# at INFO in settings.LOGGING.
audit_logger = logging.getLogger("common.audit")

# A field default, not a required argument, so a created row can never lack an
# expiry; the bound itself is env-driven.
NOTIFICATION_OUTBOX_DEFAULT_TTL_SECONDS = 3 * 24 * 60 * 60


def default_notification_outbox_expiry():
    """When a freshly written outbox row stops being worth keeping."""
    return timezone.now() + timedelta(
        seconds=getattr(
            settings,
            "NOTIFICATION_OUTBOX_TTL_SECONDS",
            NOTIFICATION_OUTBOX_DEFAULT_TTL_SECONDS,
        )
    )


class IdempotencyRecord(models.Model):
    """One completed keyed write and the answer it got (common.idempotency)."""

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="idempotency_records"
    )
    key = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    status_code = models.PositiveSmallIntegerField(null=True)
    body = models.JSONField(null=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "key"], name="uniq_idempotency_user_key"
            )
        ]

    def __str__(self):
        return f"{self.user_id}:{self.key}"


class AuditEvent(models.Model):
    """One immutable business event: what happened, to what, by whom, when.

    Both foreign keys use ``SET_NULL`` so the event outlives the rows it names,
    with identifying values preserved in ``detail``. Append-only is enforced
    on every write path: the instance ``save()``/``delete()`` guards below,
    the ``AppendOnlyQuerySet`` manager (bulk ORM writes), and a PostgreSQL
    trigger for direct SQL (see migration ``0013``).
    """

    # The vocabulary lives in the notification-registry leaf so the registry
    # can derive categories without importing this module; same enum object.
    Category = AuditCategory

    # The surface the mutation arrived through, as a filterable field. ``SYSTEM``
    # means "not attributable", never "admin".
    class Source(models.TextChoices):
        ADMIN = "admin", "Admin"
        API = "api", "API"
        SYSTEM = "system", "System"

    class EventType(models.TextChoices):
        # Built-in vocabulary constants. Membership here is NOT delivery and
        # is no longer a field constraint: the notification registry decides
        # what has a handler, and new registered events need no new member.
        ORDER_CREATED = "order.created", "Order created"
        ORDER_PAID = "order.paid", "Order paid"
        ORDER_SHIPPED = "order.shipped", "Order shipped"
        ORDER_DELIVERED = "order.delivered", "Order delivered"
        ORDER_CANCELLED = "order.cancelled", "Order cancelled"
        REFUND_SETTLED = "refund.settled", "Refund settled"
        RETURN_APPROVED = "return.approved", "Return approved"
        RETURN_RECEIVED = "return.received", "Return received"
        PAYMENT_INITIATED = "payment.initiated", "Payment intent created"
        PAYMENT_SIGNATURE_REJECTED = (
            "payment.signature_rejected",
            "Payment signature rejected",
        )
        PAYMENT_ORDER_NOT_FOUND = (
            "payment.order_not_found",
            "Payment order not found",
        )
        PAYMENT_ALREADY_PROCESSED = (
            "payment.already_processed",
            "Payment already processed",
        )
        PAYMENT_REFERENCE_MISMATCH = (
            "payment.reference_mismatch",
            "Payment reference mismatch",
        )
        PAYMENT_STOCK_CONFLICT = (
            "payment.stock_conflict",
            "Payment stock conflict",
        )
        PAYMENT_COUPON_INVALID = (
            "payment.coupon_invalid",
            "Payment coupon invalid",
        )
        # Historical: captures are now refused at the limit by
        # orders.inventory.commit_order_sale before the increment, so no
        # writer emits this. Kept so existing rows keep a valid event type.
        PAYMENT_COUPON_OVER_LIMIT = (
            "payment.coupon_over_limit",
            "Payment coupon over limit",
        )
        PAYMENT_VERIFIED = "payment.verified", "Payment verified"
        PAYMENT_STRAND_HEALED = (
            "payment.strand_healed",
            "Stranded capture healed",
        )
        AUTH_REGISTERED = "auth.registered", "Account registered"
        AUTH_LOGIN = "auth.login", "Login succeeded"
        AUTH_LOGIN_FAILED = "auth.login_failed", "Login failed"
        AUTH_THROTTLED = "auth.throttled", "Authentication request throttled"
        AUTH_EMAIL_VERIFIED = "auth.email_verified", "Email verified"
        AUTH_PASSWORD_RESET = "auth.password_reset", "Password reset"
        AUTH_ACCOUNT_ERASED = "auth.account_erased", "Account erased"
        CATALOGUE_CREATED = "catalogue.created", "Catalogue item created"
        CATALOGUE_UPDATED = "catalogue.updated", "Catalogue item updated"
        CATALOGUE_DELETED = "catalogue.deleted", "Catalogue item deleted"
        STAFF_ROLES_UPDATED = "staff.roles_updated", "Staff roles updated"

    category = models.CharField(max_length=20, choices=Category.choices, db_index=True)
    # No choices: Django choices are validation-only (no DB constraint), so
    # relaxing them is a state-only migration and registered new events are
    # recordable without an enum edit. EventType above stays for constants.
    event_type = models.CharField(max_length=50, db_index=True)
    actor = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_events",
    )
    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_events",
    )
    detail = models.JSONField(default=dict, blank=True)
    # Defaults to SYSTEM: the writer makes no staff-surface claim (see
    # ``Source``).
    source = models.CharField(
        max_length=10,
        choices=Source.choices,
        default=Source.SYSTEM,
        db_index=True,
    )
    # Correlation id of the request, blank for events written outside one.
    request_id = models.CharField(
        max_length=REQUEST_ID_MAX_LENGTH, blank=True, db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    # The queryset path is the other half of the append-only guarantee: the
    # save()/delete() guards below cannot see bulk SQL. One shared queryset
    # keeps the rule identical for every ledger that adopts it. Leave
    # Meta.base_manager_name at its default: Django's delete collector applies
    # the FK SET_NULL maintenance through the plain _base_manager, and pointing
    # that at the guarded queryset would make deleting a user or order fail.
    objects = AppendOnlyQuerySet.as_manager()

    class Meta:
        ordering = ("-created_at",)
        # Backs the audit page's order_by("-created_at", "-id") pagination
        # (ops.views.audit_log) without a per-view sort; -id breaks ties.
        indexes = [
            models.Index(
                fields=["-created_at", "-id"], name="auditevent_created_id_idx"
            )
        ]
        verbose_name = "Audit event"
        verbose_name_plural = "Audit events"

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M:%S} {self.event_type}"

    def get_event_type_display(self):
        """Builtin label, or the raw value for a registered new event."""
        return dict(self.EventType.choices).get(self.event_type, self.event_type)

    @classmethod
    def record(cls, event_type, actor=None, order=None, detail=None, source=None):
        """Append one event; the single sanctioned write path.

        Call inside the same transaction as the side effect. ``category``
        comes from the notification registry when the event is registered
        there, else from the dotted prefix; an unknown prefix raises
        ``ValueError`` loudly. The detail is sanitized here so no caller can
        bypass the scrubber.
        """
        fields = cls._fields_for(event_type, actor, order, detail, source)
        event = cls.objects.create(**fields)
        event._announce()
        return event

    @classmethod
    def record_many(cls, event_type, details, actor=None, source=None):
        """``record`` for many details of one event type, in one insert."""
        events = [
            cls(**cls._fields_for(event_type, actor, None, detail, source))
            for detail in details
        ]
        # The default manager refuses bulk inserts to force them through here.
        models.QuerySet(cls).bulk_create(events)
        for event in events:
            event._announce()

    @classmethod
    def _fields_for(cls, event_type, actor, order, detail, source):
        # The registry leaf derives from the event's prefix without importing
        # this module, so the lookup is safe at call time.
        category = category_for_event(event_type)
        if category is None:
            raise ValueError(
                f"unknown audit event {event_type!r}: no registered category "
                "and its prefix is not an AuditEvent.Category"
            )
        detail = dict(detail or {})
        key = getattr(actor, "acting_api_key", None)
        # The key's own events name it already.
        if key is not None and "key_id" not in detail:
            detail["via_key"] = {"id": key.pk, "name": key.name}
        return {
            "category": cls.Category(category),
            "event_type": event_type,
            "actor": actor if getattr(actor, "is_authenticated", False) else None,
            "order": order,
            "detail": clean_audit_payload(detail),
            "source": source or cls.Source.SYSTEM,
            "request_id": current_request_id(),
        }

    def _announce(self):
        # Emit after the insert with the stored identity, so a log reader has a
        # surface for the DB-only trail. Usernames are retained; email, phone,
        # address and full name are FORBIDDEN (docs/retention.md).
        audit_logger.info(
            "audit %s id=%s actor=%s order=%s request_id=%s detail=%s",
            self.event_type,
            self.pk,
            self.actor.username if self.actor else None,
            self.order_id,
            self.request_id or NO_REQUEST_ID,
            self.detail,
        )

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError(
                "AuditEvent rows are append-only: updating an existing "
                "event is forbidden."
            )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError(
            "AuditEvent rows are append-only: deleting an event is forbidden."
        )


class NotificationOutbox(models.Model):
    """One durable, not-yet-sent customer notification, written inside the
    business transaction that owes it.

    ``dedup_key`` prevents double-queuing, the row-locked claim makes delivery
    at-least-once and bounded by ``attempts``, and ``expires_at`` bounds how long
    any token material in ``payload`` may sit.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        DEAD = "dead", "Dead-lettered"

    # An AuditEvent.EventType value; indexed because the drain query filters on it.
    event_type = models.CharField(max_length=50, db_index=True)
    # One row per channel: dedup includes it, and this column says which
    # channel this row delivers through. db_default keeps inserts from the
    # previous backend (which names no channel) working during rollout.
    channel = models.CharField(
        max_length=20, default="email", db_default="email", db_index=True
    )
    # Derived and unique, so the database enforces idempotence. TextField because
    # a length cap would truncate keys into collisions.
    dedup_key = models.TextField(unique=True)
    payload = models.JSONField(default=dict, blank=True)
    # Indexed: the claim query and the status report both filter on it.
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # Stamped on send; NULL means never confirmed, which is not the same as PENDING.
    sent_at = models.DateTimeField(null=True, blank=True)
    # Set by the field default (NOTIFICATION_OUTBOX_TTL_SECONDS) and indexed for
    # the purge query; payload token material must not outlive it.
    expires_at = models.DateTimeField(
        db_index=True, default=default_notification_outbox_expiry
    )
    # Counts CLAIMS, not completed sends: a worker that dies after claiming still
    # consumes an attempt, which is what bounds retries. Only the claim writes it.
    attempts = models.PositiveIntegerField(default=0)
    # Earliest claimable instant: the claim pushes it out by the lease (so two
    # workers cannot take one row) and a failure by that attempt's backoff.
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)
    # Short failure text for the operator surface; cleared on success.
    last_error = models.TextField(blank=True, default="")

    class Meta:
        # FIFO drain order; pk tiebreaks rows written in the same clock tick.
        ordering = ("created_at", "pk")
        verbose_name = "Notification outbox row"
        verbose_name_plural = "Notification outbox rows"

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M:%S} {self.event_type} ({self.status})"


class NotificationIntent(models.Model):
    """Durable promise to enqueue one notification (issue #110 R2).

    Written in the money/order transaction before the outbox enqueue is
    attempted; a failed enqueue leaves the row PENDING for the replay sweep
    instead of vanishing. ``dedup_key`` mirrors the outbox identity, DONE is
    terminal, and attempts past the bound dead-letter loudly. Terminal rows
    are deleted by ``purge_notification_outbox`` past the outbox TTL,
    bounding any payload-derived residue in ``dedup_key`` (PR225-delta2).
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        DONE = "done", "Done"
        DEAD = "dead", "Dead-lettered"

    event_type = models.CharField(max_length=50, db_index=True)
    channel = models.CharField(
        max_length=20, default="email", db_default="email", db_index=True
    )
    dedup_key = models.TextField(unique=True)
    # Persisted and forwarded to the outbox enqueue on every attempt, so two
    # equal-value notifications for one order stay distinct.
    occurrence = models.TextField(null=True, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    attempts = models.PositiveIntegerField(default=0)
    # intent-claim-race: live until the claim's outcome stamp clears it.
    claimed_until = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("created_at", "pk")
        verbose_name = "Notification intent"
        verbose_name_plural = "Notification intents"

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M:%S} {self.event_type} ({self.status})"


class NotificationDrainHeartbeat(models.Model):
    """Singleton liveness stamp for the notification drain (issue #122 C4).

    Every completed drain pass rewrites this one row; the health probe
    (``ops.services._notification_pipeline_healthy``) degrades when the stamp
    is older than five beat ticks, even when the outbox is empty -- a dead
    worker owing no mail was previously invisible. A database row, not a
    cache key: with no shared cache configured the default cache is
    per-process, so a worker's stamp would never reach the web process
    serving /health/. No row at all means no drain has completed since the
    heartbeat migration was applied (the fresh-deploy grace case).
    """

    stamped_at = models.DateTimeField()

    class Meta:
        verbose_name = "Notification drain heartbeat"
        verbose_name_plural = "Notification drain heartbeats"

    def save(self, *args, **kwargs):
        self.pk = 1  # singleton, like ops.SiteSettings
        super().save(*args, **kwargs)

    @classmethod
    def stamp(cls, when=None):
        """Record one completed drain pass at ``when`` (default: now)."""
        cls.objects.update_or_create(
            pk=1, defaults={"stamped_at": when or timezone.now()}
        )

    @classmethod
    def last_stamped_at(cls):
        """The last completed drain pass, or None if none has completed."""
        return cls.objects.values_list("stamped_at", flat=True).first()

    def __str__(self):
        return f"Notification drain heartbeat {self.stamped_at:%Y-%m-%d %H:%M:%S}"


class SavedFilter(models.Model):
    """One staff user's named changelist filter, private to the account and model.

    ``params`` is a validated subset of what the changelist accepts, so replaying
    a stored spec can only narrow a listing, never widen one.
    """

    NAME_MAX_LENGTH = 60

    user = models.ForeignKey(
        "auth.User",
        on_delete=models.CASCADE,
        related_name="saved_admin_filters",
    )
    # A real reference, so uniqueness is DB-enforced and the row dies with the
    # model.
    content_type = models.ForeignKey(
        "contenttypes.ContentType",
        on_delete=models.CASCADE,
        related_name="saved_admin_filters",
    )
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    params = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("name",)
        # Re-saving a name replaces its selection: one filter per name per user
        # per model.
        constraints = [
            models.UniqueConstraint(
                fields=("user", "content_type", "name"),
                name="unique_saved_filter_per_user_model",
            )
        ]
        verbose_name = "Saved filter"
        verbose_name_plural = "Saved filters"

    def __str__(self):
        return self.name
