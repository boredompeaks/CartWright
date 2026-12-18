"""Admin-login MFA form and its failed-attempt throttle.

Split out of ``accounts.admin`` so ``config.admin`` can import the form without
importing that whole models-bearing module. Model access at request time is
resolved through ``apps.get_model``.
"""

from django import forms
from django.apps import apps
from django.conf import settings
from django.contrib.admin.forms import AdminAuthenticationForm
from rest_framework.throttling import SimpleRateThrottle

from common import totp
from common.permissions import requires_mfa

from . import mfa_trust
from .mfa_messages import (
    MFA_CODE_INVALID,
    MFA_CODE_REQUIRED,
    MFA_ENROLLMENT_REQUIRED,
)

# Generic on purpose: it names no account, ident rule or remaining time, so the
# refusal is identical regardless of who the caller tried to be.
ADMIN_LOGIN_THROTTLE_MESSAGE = (
    "Too many failed authentication attempts. Try again shortly."
)


class AdminLoginThrottle(SimpleRateThrottle):
    """Failed-attempt budget for the Django admin login form.

    DRF's throttles only see DRF views, so the API 'auth' budget never covered
    this plain-Django door; this reuses the same cache-window primitive, keyed
    per client ident and charged only on failed attempts. The rate is the
    env-driven ``ADMIN_LOGIN_THROTTLE_RATE`` knob (empty disables it).
    """

    scope = "admin-login"

    def get_rate(self):
        return getattr(settings, "ADMIN_LOGIN_THROTTLE_RATE", None) or None

    def get_cache_key(self, request, view):
        # request is the plain HttpRequest the form carries; get_ident reads only
        # headers/META. The view is unused but kept to match the base-class signature.
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }

    def _window(self, request):
        """(key, now, history) for this ident, history pruned to the window."""
        key = self.get_cache_key(request, None)
        now = self.timer()
        history = self.cache.get(key, [])
        while history and history[-1] <= now - self.duration:
            history.pop()
        return key, now, history

    def blocked(self, request):
        """True when this ident has spent its failed-attempt budget."""
        if self.rate is None:
            return False
        _, _, history = self._window(request)
        return len(history) >= self.num_requests

    def record_failure(self, request):
        """Spend one unit of the budget (one failed admin login)."""
        if self.rate is None:
            return
        key, now, history = self._window(request)
        history.insert(0, now)
        self.cache.set(key, history, self.duration)


class MFAAdminAuthenticationForm(AdminAuthenticationForm):
    """Admin login + mandatory TOTP for the MFA population (SPEC-17-05).

    The second enforcement surface for R-17.9: the accounts
    :func:`common.permissions.requires_mfa` names (PRISTINE-13b: superusers,
    ``staff.manage`` holders, and every role holding a money/PII/stock
    capability) must present a valid TOTP code in the login form, and an
    unenrolled required account is refused with the enrollment path named —
    same predicate and same semantics as the staff API login. ``user_cache``
    is set only after the password validates, so MFA errors appear only for
    correct credentials (nothing is leaked to a caller who failed the first
    factor). Accounts outside that population log in exactly as before — the
    field is optional and unused for them.

    SPEC-20-8b: a device this browser was trusted on skips the fresh code
    here too, through :func:`accounts.mfa_trust.is_trusted_device` — the
    SAME decision the staff API serializer makes, so the directive "don't
    challenge me every login" holds on the primary staff door and there is
    exactly one implementation of the rule to keep honest. ``AdminSite.login``
    hands the request to ``LoginView``, which passes it to the form, so
    ``self.request.COOKIES`` is where the signed marker lives. Everything
    below the skip is the unchanged pre-SPEC-20-8 challenge.

    Q-S4 [F8]: the whole exchange is wrapped in
    :class:`AdminLoginThrottle` — the API 'auth' scope never covered this
    plain-Django door, and the form is where that gap is closed.
    """

    totp = forms.CharField(
        label="Authentication code",
        required=False,
        widget=forms.TextInput(
            attrs={
                "inputmode": "numeric",
                "autocomplete": "one-time-code",
            }
        ),
    )

    def clean(self):
        """Password + MFA, wrapped in the failed-attempt budget.

        The budget is checked before the password is evaluated and spent on
        every ValidationError, so it bounds failures, never honest traffic; a
        form built without a request (as the tests do) skips the throttle.
        """
        request = getattr(self, "request", None)
        throttle = AdminLoginThrottle()
        if request is not None and throttle.blocked(request):
            raise forms.ValidationError(ADMIN_LOGIN_THROTTLE_MESSAGE)
        try:
            return self._clean_with_mfa()
        except forms.ValidationError:
            if request is not None:
                throttle.record_failure(request)
            raise

    def _clean_with_mfa(self):
        cleaned_data = super().clean()
        user = getattr(self, "user_cache", None)
        if user is None or not requires_mfa(user):
            return cleaned_data
        device = apps.get_model("accounts", "TOTPDevice").active_for(user)
        if device is None:
            raise forms.ValidationError(MFA_ENROLLMENT_REQUIRED)
        # The shared skip decision, read only after the enrollment check:
        # a stale grant must not answer a disabled factor.
        if mfa_trust.is_trusted_device(getattr(self, "request", None), user, device):
            return cleaned_data
        code = cleaned_data.get("totp")
        if not code:
            raise forms.ValidationError(MFA_CODE_REQUIRED)
        counter = totp.verify_code(
            device.secret,
            code,
            at_time=totp.now(),
            last_used_counter=device.last_used_counter,
        )
        if counter is None or not device.advance_watermark(counter):
            raise forms.ValidationError(MFA_CODE_INVALID)
        return cleaned_data
