"""Who is asked for a second factor. Every sign-in door asks here.

:func:`common.permissions.requires_mfa` is who MUST enroll and
:func:`common.permissions.may_enroll_mfa` who MAY. Anyone holding an active
device is asked for it, however they came to have it.
"""

from django.db import transaction

from common.locking import lock_user
from common.permissions import requires_mfa

from .models import TOTPDevice


def factor_applies(user):
    return requires_mfa(user) or TOTPDevice.active_for(user) is not None


def sign_in_factor(user):
    """``(code_required, active_device)`` for a password that just passed."""
    with transaction.atomic():
        # Waits for an enrollment in flight. A refresh token minted before this
        # answer is then either revoked by that enrollment or challenged here.
        if user.is_staff:
            lock_user(user)
        device = TOTPDevice.active_for(user)
    return device is not None or requires_mfa(user), device
