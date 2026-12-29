"""Issuing and revoking staff API keys."""

import hashlib
import secrets
from datetime import timedelta

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from rest_framework.request import Request

from common.models import AuditEvent
from orders.locking import lock_user

from .models import ApiKey

# Fixed marker so secret scanners (and our own error scrubber) can find a leak.
KEY_MARKER = "cwk_"
PREFIX_LENGTH = 12
DEFAULT_LIFETIME_DAYS = 90
MAX_LIFETIME_DAYS = 365
LAST_USED_GRANULARITY = timedelta(minutes=10)


class KeyRefused(Exception):
    pass


def may_hold_keys(user):
    return user.is_active and user.is_staff and not user.is_superuser


def key_digest(raw):
    # A fast hash is enough: the key is 256 random bits, not a password.
    return hashlib.sha256(raw).hexdigest()


def create_key(user, name, days=DEFAULT_LIFETIME_DAYS):
    """``(row, secret)`` for ``user``; the secret exists nowhere else."""
    if not 1 <= days <= MAX_LIFETIME_DAYS:
        raise KeyRefused(f"Lifetime must be 1 to {MAX_LIFETIME_DAYS} days.")
    with transaction.atomic():
        current = lock_user(user)
        # Re-read under the lock: a password change or demotion that committed
        # since this request signed in must not be outlived by a new key.
        if not may_hold_keys(current) or current.password != user.password:
            raise KeyRefused("This account cannot create API keys.")
        token = KEY_MARKER + secrets.token_urlsafe(32)
        key = ApiKey.objects.create(
            user=current,
            name=name,
            prefix=token[:PREFIX_LENGTH],
            digest=key_digest(token.encode()),
            expires_at=timezone.now() + timedelta(days=days),
        )
        _record("auth.api_key_created", current, key)
    return key, token


def revoke_key(key, actor):
    """Idempotent: only the call that revokes records it."""
    with transaction.atomic():
        revoked = ApiKey.objects.filter(pk=key.pk, revoked_at__isnull=True).update(
            revoked_at=timezone.now()
        )
        if revoked:
            _record("auth.api_key_revoked", actor, key)


def revoke_user_keys(user):
    with transaction.atomic():
        live = list(
            ApiKey.objects.select_for_update()
            .filter(user=user, revoked_at__isnull=True)
            .order_by("pk")
        )
        if not live:
            return
        ApiKey.objects.filter(pk__in=[key.pk for key in live]).update(
            revoked_at=timezone.now()
        )
        for key in live:
            _record("auth.api_key_revoked", user, key)


def revoke_keys_on_password_change(
    sender: type[User],
    instance: User,
    update_fields: frozenset[str] | None = None,
    **kwargs: object,
) -> None:
    """Runs before and after the user row is written.

    Before, so a failed revoke blocks the change. After, to catch a key created
    in between, which the row lock now rules out from here on. A rehash at
    login is not a change: Django clears ``_password`` for it.
    """
    if instance.pk is None:
        return
    if update_fields is not None and "password" not in update_fields:
        return
    if instance._password is None and instance.has_usable_password():
        return
    revoke_user_keys(instance)


def record_use(request: Request) -> None:
    _record(
        "auth.api_key_used",
        request.user,
        request.auth,
        method=request.method,
        path=request.path,
    )


def _record(event_type: str, actor: User, key: ApiKey, **extra: object) -> None:
    AuditEvent.record(
        event_type,
        actor=actor,
        detail={"key_id": key.pk, "key_prefix": key.prefix, **extra},
        source=AuditEvent.Source.API,
    )
