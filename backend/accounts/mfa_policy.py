"""Who is asked for a second factor. Every sign-in door asks here.

:func:`common.permissions.requires_mfa` is who MUST enroll and
:func:`common.permissions.may_enroll_mfa` who MAY. Anyone whose two-factor
is on is asked for it, however they came to have it.
"""

from django.db import transaction

from common.locking import lock_user
from common.permissions import may_enroll_mfa, requires_mfa

from .mfa_messages import MFA_ENROLLMENT_REQUIRED, MFA_RESET_REQUIRED
from .models import TOTPDevice


def factor_applies(user):
    return requires_mfa(user) or TOTPDevice.is_on_for(user)


def sign_in_factor(user):
    """``(code_required, active_device)`` for a password that just passed."""
    with transaction.atomic():
        # Waits for an enrollment in flight. A refresh token minted before this
        # answer is then either revoked by that enrollment or challenged here.
        if user.is_staff:
            lock_user(user)
        device = TOTPDevice.objects.filter(user=user).first()
    active = device if device is not None and device.is_active else None
    return (device is not None and device.is_on) or requires_mfa(user), active


def no_device_message(user):
    """What to tell someone who owes a code and has no device that can give one."""
    return MFA_ENROLLMENT_REQUIRED if may_enroll_mfa(user) else MFA_RESET_REQUIRED
