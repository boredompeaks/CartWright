"""Issuing and revoking staff API keys."""

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.hashers import is_password_usable
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from rest_framework.request import Request

from common.error_codes import ErrorCode
from common.gateway_mode import install_mode
from common.models import AuditEvent
from common.money import quantize_money
from common.permissions import user_has_capability
from common.roles import KEY_SCOPES
from orders.locking import lock_user

from .mfa_messages import MFA_APP_CODE_NEEDED
from .models import (
    ApiKey,
    FactorGeneration,
    MFAEnrollmentToken,
    RecoveryCode,
    TOTPDevice,
)

logger = logging.getLogger(__name__)

# The marker (``cw_live_`` or ``cw_test_``) and eight characters of the secret.
# common.redact and .gitleaks.toml know the markers, and 1.0.0's ``cwk_``.
PREFIX_LENGTH = 16
MONEY_CEILING = Decimal(10) ** 8
REFUSAL_RECORD_SECONDS = 60
DEFAULT_LIFETIME_DAYS = 90
MAX_LIFETIME_DAYS = 365
LAST_USED_GRANULARITY = timedelta(minutes=10)


class KeyRefused(Exception):
    """``message`` is written for the person asking and safe to show them."""

    code: ErrorCode | None = None

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class CodeRefused(KeyRefused):
    code = ErrorCode.MFA_CODE_INVALID


class MfaNotSetUp(KeyRefused):
    code = ErrorCode.MFA_REQUIRED


def may_hold_keys(user):
    return user.is_active and user.is_staff and not user.is_superuser


def unusable_reason(key):
    """Why ``key`` cannot sign in now, or None."""
    if key.revoked_at is not None:
        return "revoked"
    if key.expires_at <= timezone.now():
        return "expired"
    if not may_hold_keys(key.user):
        return "owner"
    if key.mode and key.mode != install_mode():
        return "mode"
    return None


def key_status(key):
    """For the owner's pages only: a caller presenting a dead key learns nothing."""
    reason = unusable_reason(key)
    if reason == "revoked":
        return "revoked"
    if reason == "expired":
        return f"expired {key.expires_at:%Y-%m-%d}"
    if reason == "owner":
        return "refused: the owner is inactive, not staff or a superuser"
    if reason == "mode":
        return f"refused: {key.mode} key, this store runs {install_mode()}"
    return f"active, expires {key.expires_at:%Y-%m-%d}"


def key_digest(raw):
    # A fast hash is enough: the key is 256 random bits, not a password.
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class Grant:
    """What a new key may do, checked against the person asking."""

    scopes: list[str]
    refund_limit: Decimal | None = None
    refund_daily_limit: Decimal | None = None


def _refund_limits(refund_limit, refund_daily_limit):
    limits = (refund_limit, refund_daily_limit)
    if None in limits:
        raise KeyRefused(
            "A key that issues refunds needs a limit per refund and a daily limit."
        )
    for limit in limits:
        if not limit.is_finite() or limit <= 0 or limit >= MONEY_CEILING:
            raise KeyRefused("Refund limits must be positive amounts.")
        if limit != quantize_money(limit):
            raise KeyRefused("Refund limits have at most 2 decimal places.")
    if refund_limit > refund_daily_limit:
        raise KeyRefused("The limit per refund cannot be above the daily limit.")
    return limits


def check_grant(user, scopes, refund_limit=None, refund_daily_limit=None):
    """The :class:`Grant` ``user`` may put on a key, or ``KeyRefused``."""
    if not may_hold_keys(user):
        raise KeyRefused("This account cannot create API keys.")
    wanted = sorted(set(scopes))
    if not wanted:
        raise KeyRefused("Choose at least one scope.")
    for scope in wanted:
        if scope not in KEY_SCOPES:
            raise KeyRefused(f"{scope} cannot be given to an API key.")
        if not user_has_capability(user, scope):
            raise KeyRefused(f"Your roles do not allow {scope}.")
    if "refunds.create" in wanted:
        limits = _refund_limits(refund_limit, refund_daily_limit)
        return Grant(wanted, *limits)
    if refund_limit is not None or refund_daily_limit is not None:
        raise KeyRefused("Refund limits need the refunds.create scope.")
    return Grant(wanted)


@sensitive_variables("secret", "token")
def create_key(
    user,
    name,
    days=DEFAULT_LIFETIME_DAYS,
    *,
    scopes,
    refund_limit=None,
    refund_daily_limit=None,
    generation=None,
):
    """``(row, secret)`` for ``user``; the secret exists nowhere else."""
    if not 1 <= days <= MAX_LIFETIME_DAYS:
        raise KeyRefused(f"Lifetime must be 1 to {MAX_LIFETIME_DAYS} days.")
    with transaction.atomic():
        current = lock_user(user)
        # Re-read under the lock: a password change, demotion or MFA reset that
        # committed since this request signed in must not be outlived by a new key.
        if current.password != user.password or TOTPDevice.active_for(current) is None:
            raise KeyRefused("This account cannot create API keys.")
        if generation is not None and generation != FactorGeneration.of(current):
            raise CodeRefused("Your authenticator changed. Enter a code from it.")
        grant = check_grant(current, scopes, refund_limit, refund_daily_limit)
        mode = install_mode()
        token = f"cw_{mode}_{secrets.token_urlsafe(32)}"
        refunds = grant.refund_limit is not None
        key = ApiKey.objects.create(
            user=current,
            name=name,
            prefix=token[:PREFIX_LENGTH],
            digest=key_digest(token.encode()),
            expires_at=timezone.now() + timedelta(days=days),
            scopes=grant.scopes,
            mode=mode,
            refund_limit=grant.refund_limit,
            refund_daily_limit=grant.refund_daily_limit,
            refund_currency=settings.DEFAULT_CURRENCY if refunds else "",
        )
        _record(
            "auth.api_key_created",
            current,
            key,
            scopes=grant.scopes,
            mode=mode,
            refund_limit=grant.refund_limit,
            refund_daily_limit=grant.refund_daily_limit,
        )
    return key, token


@sensitive_variables("code", "secret", "token")
def create_key_with_code(user, code, name, days=DEFAULT_LIFETIME_DAYS, **grant):
    """:func:`create_key` behind a fresh authenticator code, for every surface."""
    # First, so a mistake in the form does not spend the code.
    check_grant(user, **grant)
    # Not a guess at the app code, so it must not count towards the lockout.
    if RecoveryCode.looks_like(code):
        raise CodeRefused(MFA_APP_CODE_NEEDED)
    # Before the device, so a change racing this leaves the number stale.
    generation = FactorGeneration.of(user)
    device = TOTPDevice.active_for(user)
    if device is None:
        raise MfaNotSetUp("Set up multi-factor authentication first.")
    if device.consume_code(code) is None:
        raise CodeRefused("That code is not valid. Wait for the next one.")
    return create_key(user, name, days, generation=generation, **grant)


def visible_keys(user):
    """Your own; everyone's for a superuser or ``staff.manage`` holder."""
    keys = ApiKey.objects.select_related("user")
    if user.is_superuser or user_has_capability(user, "staff.manage"):
        return keys
    return keys.filter(user=user)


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


def record_refusal(key: ApiKey, reason: str, request: Request) -> None:
    """Record a known key being turned away, at most once a minute per reason."""
    marker = f"api-key-refused:{key.pk}:{reason}"
    try:
        first = cache.add(marker, 1, REFUSAL_RECORD_SECONDS)
    except Exception:
        # Without the cache nothing holds the ledger to one row a minute.
        logger.warning("api_key_refusal_unrecorded key=%s reason=%s", key.pk, reason)
        return
    if first:
        _record(
            "auth.api_key_refused",
            key.user,
            key,
            reason=reason,
            method=request.method,
            path=request.path,
        )


def _record(event_type: str, actor: User | None, key: ApiKey, **extra: object) -> None:
    AuditEvent.record(
        event_type,
        actor=actor,
        detail={
            "key_id": key.pk,
            "key_prefix": key.prefix,
            "key_name": key.name,
            **extra,
        },
        source=AuditEvent.Source.API,
    )
