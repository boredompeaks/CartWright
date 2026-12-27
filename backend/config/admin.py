"""Admin site wiring for SPEC-17-05 [R-17.9]: staff MFA at the admin door.

``MFAAdminConfig`` (``config.apps``) replaces ``django.contrib.admin`` in
INSTALLED_APPS and swaps the (lazily built) default site for ``MFAAdminSite``,
whose login form demands a valid TOTP code from the MFA population
(:func:`common.permissions.requires_mfa`). Registration, URLs and the
``admin:`` namespace are untouched — every ``@admin.register`` and
``admin.site._registry`` pin in the suite keeps working because this
subclass IS the default site now.

SPEC-20-13 adds the enrollment REACH the same page was missing: mandatory
MFA refuses an unenrolled privileged login, so the login template has to
be able to send that account somewhere to enroll. The two hooks below only
put the configured enrollment URL (and whether MFA is the reason the last
attempt failed) into the template context — the enforcement half of this
feature is untouched.
"""

from django.conf import settings
from django.contrib.admin import AdminSite

from accounts.mfa_form import MFAAdminAuthenticationForm
from accounts.mfa_messages import MFA_ENROLLMENT_REQUIRED
from backoffice.branding import admin_branding
from backoffice.nav import regroup_app_list
from backoffice.onboarding_steps import is_setup_capable
from backoffice.preferences import resolve_preferences
from config.apps import MFAAdminConfig  # noqa: F401

WIZARD_SESSION_KEY = "backoffice_show_wizard"


class MFAAdminSite(AdminSite):
    @property
    def login_form(self):
        return MFAAdminAuthenticationForm

    def each_context(self, request):
        context = super().each_context(request)
        context["mfa_enroll_url"] = settings.MFA_ENROLL_URL
        context.update(admin_branding())
        return context

    def get_app_list(self, request, app_label=None):
        return regroup_app_list(super().get_app_list(request, app_label))

    def index(self, request, extra_context=None):
        user = request.user
        if user.is_authenticated and user.is_active and user.is_staff:
            first_login = request.session.pop(WIZARD_SESSION_KEY, False)
            if first_login and is_setup_capable(user):
                prefs = resolve_preferences(user)
                dismissed = bool(
                    prefs.row is not None and prefs.row.setup_dismissed_at is not None
                )
                if (
                    prefs.onboarding_completed_at is None
                    and not dismissed
                    and not prefs.ui_state.get("skipped")
                ):
                    extra_context = {
                        **(extra_context or {}),
                        "backoffice_show_setup_modal": True,
                    }
        return super().index(request, extra_context)

    def login(self, request, extra_context=None):
        response = super().login(request, extra_context)
        if (
            request.method == "POST"
            and response.status_code == 302
            and request.user.is_authenticated
            and request.user.is_staff
            and request.user.is_active
        ):
            # Only a real login POST sets this, so force_login-based flows never
            # redirect the first admin index visit to the setup guide.
            request.session[WIZARD_SESSION_KEY] = True
        # The mandatory-MFA block arrives as a NON-field form error, so the template
        # keys off this flag rather than matching message text.
        context = getattr(response, "context_data", None)
        if context is None:
            return response
        form = context.get("form")
        context["mfa_enrollment_blocked"] = any(
            MFA_ENROLLMENT_REQUIRED in error for error in form.non_field_errors()
        )
        return response
