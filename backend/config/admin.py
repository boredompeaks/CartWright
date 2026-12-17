"""Admin site wiring for SPEC-17-05 [R-17.9]: staff MFA at the admin door.

``MFAAdminConfig`` replaces ``django.contrib.admin`` in INSTALLED_APPS and
swaps the (lazily built) default site for ``MFAAdminSite``, whose login
form demands a valid TOTP code from the MFA population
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
from django.contrib.admin.apps import AdminConfig
from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST


@staff_member_required
@require_POST
def dismiss_entitlement_banner(request):
    """Dismiss the admin banner for this session only.

    A dedicated endpoint: the banner sits on every admin page, so posting
    it to the current URL would let a Dismiss click confirm whatever
    mutation view is open (a delete confirmation, for example). The return
    target is a validated local URL.
    """
    request.session["entitlement_banner_dismissed"] = True
    target = request.POST.get("next") or ""
    if not url_has_allowed_host_and_scheme(
        target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        target = reverse("admin:index")
    return redirect(target)


def _entitlement_banner(request):
    """Non-blocking licence banner context for every admin page.

    Never raises and never blocks: a failed read is a configuration
    warning with the full mask, not a downgrade. Storefront/checkout never
    render admin templates, so they never see it.
    """
    try:
        from ops import entitlement as ent

        cached = getattr(request, "_entitlement_safe_context", None)
        if cached is not None:
            entitlement = getattr(cached, "entitlement", cached)
        else:
            context = ent.build_monthly_kpi_context_safe()
            entitlement = context.entitlement
            request._entitlement_safe_context = context
        error_class = getattr(entitlement, "error_class", ent.ERROR_COMPLIANT)
        parsed = ent.parse_license()
        exp = parsed.exp
        now = ent._effective_now()
        grace_days = None
        if exp is not None and error_class in (
            ent.ERROR_EXPIRED,
            ent.ERROR_OVER_LIMIT_FREE,
            ent.ERROR_OVER_SEAT_COMMERCIAL,
        ):
            from datetime import datetime, timedelta

            grace_end = datetime.fromtimestamp(exp, tz=now.tzinfo) + timedelta(
                days=ent.RENEWAL_GRACE_DAYS
            )
            grace_days = max(0, (grace_end - now).days)
        kind = "info"
        if error_class == ent.ERROR_CONFIG:
            kind = "config"
        elif error_class == ent.ERROR_INTEGRITY:
            kind = "integrity"
        mask = int(getattr(entitlement, "feature_mask", ent.FEATURE_ALL) or 0)
        return {
            "tier": entitlement.tier,
            "lic_id": entitlement.lic_id,
            "status": entitlement.status,
            "error_class": error_class,
            "expires_at": exp,
            "grace_days": grace_days,
            "breach": ", ".join(entitlement.breach_reasons),
            "kind": kind,
            "degraded": not bool(mask & ent.CONVENIENCE_FEATURES),
            "warning": bool(entitlement.warning),
        }
    except Exception:
        return None


class MFAAdminSite(AdminSite):
    @property
    def login_form(self):
        # Lazy import: this module loads as an AppConfig before the app registry is
        # ready, and accounts.admin imports models.
        from accounts.admin import MFAAdminAuthenticationForm

        return MFAAdminAuthenticationForm

    def each_context(self, request):
        context = super().each_context(request)
        context["mfa_enroll_url"] = settings.MFA_ENROLL_URL
        # RequestFactory callers (admin method tests) have no session: the
        # banner must never turn a context build into a 500.
        session = getattr(request, "session", None)
        dismissed = bool(
            session is not None and session.get("entitlement_banner_dismissed")
        )
        context["entitlement_banner"] = (
            None if dismissed else _entitlement_banner(request)
        )
        return context

    def login(self, request, extra_context=None):
        response = super().login(request, extra_context)
        # The mandatory-MFA block arrives as a NON-field form error, so the template
        # keys off this flag rather than matching message text.
        context = getattr(response, "context_data", None)
        if context is None:
            return response
        from accounts.models import MFA_ENROLLMENT_REQUIRED

        form = context.get("form")
        context["mfa_enrollment_blocked"] = any(
            MFA_ENROLLMENT_REQUIRED in error for error in form.non_field_errors()
        )
        return response


class MFAAdminConfig(AdminConfig):
    default_site = "config.admin.MFAAdminSite"
