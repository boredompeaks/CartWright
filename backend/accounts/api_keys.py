"""Issuing and revoking staff API keys."""

import hashlib
import secrets
from datetime import timedelta

from django.contrib.auth.hashers import is_password_usable
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from rest_framework.request import Request

from common.models import AuditEvent
from orders.locking import lock_user

from .models import ApiKey, MFAEnrollmentToken, TOTPDevice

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


@sensitive_variables("secret", "token")
def create_key(user, name, days=DEFAULT_LIFETIME_DAYS):
    """``(row, secret)`` for ``user``; the secret exists nowhere else."""
    if not 1 <= days <= MAX_LIFETIME_DAYS:
        raise KeyRefused(f"Lifetime must be 1 to {MAX_LIFETIME_DAYS} days.")
    with transaction.atomic():
        current = lock_user(user)
        # Re-read under the lock: a password change, demotion or MFA reset that
        # committed since this request signed in must not be outlived by a new key.
        if (
            not may_hold_keys(current)
            or current.password != user.password
            or TOTPDevice.active_for(current) is None
        ):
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
        # Serialises with create_key, whose new row this query could not see.
        lock_user(user)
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


def _save_ends_keys(user: User, update_fields: frozenset[str] | None) -> bool:
    def written(field):
        return update_fields is None or field in update_fields

    if (
        (written("is_active") and not user.is_active)
        or (written("is_staff") and not user.is_staff)
        or (written("is_superuser") and user.is_superuser)
    ):
        return True
    if not written("password"):
        return False
    # A rehash at login is not a change: Django clears ``_password`` for it.
    if user._password is not None:
        return True
    if user.has_usable_password():
        return False
    # ``set_unusable_password`` leaves no ``_password``; only the switch counts.
    stored = User.objects.filter(pk=user.pk).values_list("password", flat=True)
    return bool(is_password_usable(stored.first()))


def revoke_keys_before_user_save(
    sender: type[User],
    instance: User,
    update_fields: frozenset[str] | None = None,
    **kwargs: object,
) -> None:
    """Before the write, so a failed revoke blocks the change.

    ``QuerySet.update()`` sends no signal; the live check still refuses the key.
    """
    ends = not instance._state.adding and _save_ends_keys(instance, update_fields)
    instance._ends_api_keys = ends
    if ends:
        _end_issued_credentials(instance)


def revoke_keys_after_user_save(
    sender: type[User], instance: User, **kwargs: object
) -> None:
    """Again after it, for a key created before the row lock was held."""
    if getattr(instance, "_ends_api_keys", False):
        _end_issued_credentials(instance)


def _end_issued_credentials(user: User) -> None:
    revoke_user_keys(user)
    MFAEnrollmentToken.objects.filter(user=user).delete()


def revoke_keys_before_factor_save(
    sender: type[TOTPDevice],
    instance: TOTPDevice,
    update_fields: frozenset[str] | None = None,
    **kwargs: object,
) -> None:
    """Disabling or re-enrolling MFA ends the keys it vouched for.

    Before the write, which keeps the ``User -> TOTPDevice`` lock order.
    """
    if instance._state.adding or instance.enabled:
        return
    if update_fields is None or "enabled" in update_fields:
        revoke_user_keys(instance.user)


def revoke_keys_before_factor_delete(
    sender: type[TOTPDevice], instance: TOTPDevice, origin: object, **kwargs: object
) -> None:
    # A deleted user takes its keys with it; only a removed factor revokes.
    if getattr(origin, "model", type(origin)) is TOTPDevice:
        revoke_user_keys(instance.user)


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
