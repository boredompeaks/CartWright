"""Staff onboarding and recovery: enrollment tokens, devices, recovery codes."""

import logging
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from common import totp
from common.models import AuditEvent
from common.notifications import send_email
from common.permissions import (
    may_enroll_mfa,
    user_has_capability,
    user_may_assign_role,
)
from common.roles import STAFF_ROLES
from orders.locking import lock_user

from .api_keys import revoke_user_keys
from .models import (
    FactorGeneration,
    MFAEnrollmentToken,
    RecoveryCode,
    TOTPDevice,
    secret_digest,
)
from .sessions import end_user_sessions

logger = logging.getLogger(__name__)

TOKEN_LIFETIME = timedelta(hours=24)
RECOVERY_CODE_COUNT = 8

TOKEN_REFUSED = (
    "The enrollment token is missing, wrong or expired. If you have a refresh "
    "cookie, call token/refresh first and retry with the new access token. "
    "Ask an administrator for a new token if you can't, or are still refused. Superusers run "
    "manage.py enroll_superuser_mfa <username> on the server."
)
ALREADY_ENROLLED = (
    "A device is already enrolled. Sign in and use the authenticated setup "
    "path, or ask an administrator to reset your MFA."
)


TOKEN_USELESS = (
    "This account is not staff, so it can't set up an authenticator. Use Reset MFA: "
    "it removes their two-factor and they sign in with their password."
)


class Refused(Exception):
    """The message is safe to show and says what to do next."""


class CodeRefused(Refused):
    """The code, or the device it belonged to, is no longer good."""


class TokenRefused(Refused):
    """No live enrollment token."""


class AlreadyEnrolled(Refused):
    """A device became active first."""


def refusal_to_manage(actor, target):
    """Why ``actor`` may not issue or reset ``target``'s MFA, or None."""
    if not (actor.is_active and actor.is_staff):
        return "Sign in to the admin with a staff account."
    if not (actor.is_superuser or user_has_capability(actor, "staff.manage")):
        return "Ask an administrator who can manage staff."
    if actor.pk == target.pk:
        return "You can't do this to your own account. Ask another administrator."
    if target.is_superuser:
        return (
            "Superusers are enrolled on the server: "
            "manage.py enroll_superuser_mfa <username> --reset"
        )
    if not (target.is_active and (target.is_staff or TOTPDevice.is_on_for(target))):
        return (
            "This account does not use MFA. Make it active and tick Staff status first."
        )
    if not actor.is_superuser and _outranks(target, actor):
        return (
            "This account has rights you don't have. Ask an administrator who holds "
            "their roles, or a superuser."
        )
    return None


def refusal_to_issue_token(actor, target):
    refusal = refusal_to_manage(actor, target)
    if refusal is None and not may_enroll_mfa(target):
        return TOKEN_USELESS
    return refusal


def _outranks(target, actor):
    roles = target.groups.filter(name__in=STAFF_ROLES).values_list("name", flat=True)
    return any(not user_may_assign_role(actor, role) for role in roles) or bool(
        target.get_all_permissions() - actor.get_all_permissions()
    )


def _lock_manageable(actor, target, generation):
    """``generation`` is the one the actor was looking at when they asked."""
    target = lock_user(target)
    refusal = refusal_to_manage(actor, target)
    if refusal:
        raise Refused(refusal)
    if str(FactorGeneration.of(target)) != str(generation):
        raise Refused(
            "Their two-factor setup changed since this page was opened, so this "
            "request did nothing. Open it again if you still want to."
        )
    return target


@sensitive_variables("token")
def issue_token(actor, target, generation):
    """A new token for a staff member with no device; the old one dies."""
    with transaction.atomic():
        target = _lock_manageable(actor, target, generation)
        if not may_enroll_mfa(target):
            raise Refused(TOKEN_USELESS)
        if TOTPDevice.active_for(target) is not None:
            raise Refused("They already have a device. Use Reset MFA instead.")
        # So a second submit of the same page cannot kill the token just sent.
        FactorGeneration.bump(target)
        return _mint_token(actor, target)


@sensitive_variables("token")
def reset_mfa(actor, target, generation):
    """End everything the old factor vouched for, and issue a new token if
    the account may enroll again."""
    with transaction.atomic():
        target = _lock_manageable(actor, target, generation)
        end_access(target)
        _audit("auth.mfa_reset", actor, target)
        return _mint_token(actor, target) if may_enroll_mfa(target) else None


def end_access(user):
    """Device, trust, recovery codes, token, API keys and sessions.

    Caller holds the transaction and ``user``'s row lock.
    """
    TOTPDevice.objects.filter(user=user).delete()
    RecoveryCode.objects.filter(user=user).delete()
    MFAEnrollmentToken.objects.filter(user=user).delete()
    revoke_user_keys(user)
    end_user_sessions(user)


@sensitive_variables("token")
def _mint_token(actor, target):
    token = secrets.token_urlsafe(24)
    MFAEnrollmentToken.objects.update_or_create(
        user=target,
        defaults={
            "digest": secret_digest(token),
            "expires_at": timezone.now() + TOKEN_LIFETIME,
        },
    )
    _audit("auth.mfa_enrollment_token_issued", actor, target)
    return token


def _audit(event_type, actor, target):
    AuditEvent.record(
        event_type,
        actor=actor,
        detail={"target_id": target.pk, "target_username": target.get_username()},
        source=AuditEvent.Source.ADMIN,
    )


def storefront_enroll_url():
    """The enrollment page, or "" when a recipient could not open it."""
    url = settings.MFA_ENROLL_URL
    return "" if urlsplit(url).hostname in (None, "localhost", "127.0.0.1") else url


@sensitive_variables("token")
def send_token_email(user, token):
    """False when nothing was sent; the caller still shows the token once."""
    if not user.email:
        return False
    try:
        send_email(
            "mfa_enrollment",
            {
                "username": user.get_username(),
                "token": token,
                "enroll_url": storefront_enroll_url(),
                "hours": int(TOKEN_LIFETIME.total_seconds() // 3600),
            },
            "Set up your staff sign-in",
            user.email,
        )
    except Exception as error:
        # The class only: an SMTP error message can carry the address.
        logger.error("enrollment email failed: %s", type(error).__name__)
        return False
    return True


@sensitive_variables("token")
def begin_enrollment(user, current, token, session_generation):
    """A fresh, not yet enabled secret for ``user``.

    ``current`` is the device as the caller saw it; when it was enabled the
    caller has already spent a code on it, and replacing it ends every sign-in.
    Otherwise the caller needs a live token, unless their session signed in under
    the current factor generation.
    """
    with transaction.atomic():
        user = lock_user(user)
        device = TOTPDevice.objects.filter(user=user).first()
        if current is not None and current.enabled:
            if device is None or not device.enabled or device.secret != current.secret:
                raise CodeRefused
            # Only the caller, who proved the factor, may finish the swap.
            end_user_sessions(user)
        elif device is not None and device.enabled:
            raise AlreadyEnrolled
        elif not (
            (device is not None and session_generation == FactorGeneration.of(user))
            or MFAEnrollmentToken.is_live(user, token)
        ):
            raise TokenRefused
        if device is None:
            device = TOTPDevice(user=user)
        device.replacing = device.replacing or device.enabled
        _rotate_secret(device)
        device.enabled = False
        device.confirmed_at = None
        device.save()
    return device


def _rotate_secret(device):
    device.secret = totp.generate_secret()
    device.last_used_counter = None
    # A rotated secret is a new factor, so prior trust lapses.
    device.trusted_until = None


@sensitive_variables("token", "codes")
def finish_enrollment(user, device, token, token_required):
    """Enable ``device`` once its code has been spent; returns recovery codes."""
    with transaction.atomic():
        user = lock_user(user)
        row = TOTPDevice.objects.select_for_update().filter(pk=device.pk).first()
        # A reset, a newer setup or another confirm since the code matched wins.
        if row is None or row.secret != device.secret or row.enabled:
            raise CodeRefused
        if token_required and not MFAEnrollmentToken.is_live(user, token):
            raise TokenRefused
        row.confirmed_at = timezone.now()
        row.enabled = True
        row.replacing = False
        row.save(update_fields=["confirmed_at", "enabled", "replacing"])
        MFAEnrollmentToken.objects.filter(user=user).delete()
        end_user_sessions(user)
        codes = replace_recovery_codes(user)
        AuditEvent.record("auth.mfa_enrolled", actor=user)
    return codes


def lock_live_device(user, device):
    """``(user, row)``, locked, if ``device``'s factor is still the live one.

    Caller holds the transaction and has spent a code on ``device``.
    """
    user = lock_user(user)
    live = TOTPDevice.active_for(user)
    if live is None or live.secret != device.secret:
        raise CodeRefused
    return user, live


def disable_device(user, device):
    """Caller holds the transaction and has spent a code on ``device``."""
    user, live = lock_live_device(user, device)
    live.enabled = False
    # Disabled factor has nothing to trust, so clear the trusted TTL.
    live.trusted_until = None
    live.replacing = False
    live.save(update_fields=["enabled", "trusted_until", "replacing"])
    end_user_sessions(user)


@sensitive_variables("codes")
def regenerate_recovery_codes(user, device):
    with transaction.atomic():
        user, _ = lock_live_device(user, device)
        codes = replace_recovery_codes(user)
        AuditEvent.record("auth.mfa_recovery_codes_regenerated", actor=user)
    return codes


@sensitive_variables("codes")
def replace_recovery_codes(user):
    """Caller holds the transaction and ``user``'s row lock."""
    codes = []
    for _ in range(RECOVERY_CODE_COUNT):
        raw = secrets.token_hex(10)
        codes.append("-".join(raw[i : i + 5] for i in range(0, len(raw), 5)))
    RecoveryCode.objects.filter(user=user).delete()
    RecoveryCode.objects.bulk_create(
        RecoveryCode(user=user, digest=RecoveryCode.digest_of(code)) for code in codes
    )
    return codes
