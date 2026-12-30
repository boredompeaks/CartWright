"""Staff pages for API keys: create and revoke your own; ``staff.manage``
holders may also list and revoke other people's. Secrets are never stored, so
nobody can see one after it is shown."""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from accounts.api_keys import (
    DEFAULT_LIFETIME_DAYS,
    MAX_LIFETIME_DAYS,
    KeyRefused,
    create_key,
    may_hold_keys,
    revoke_key,
)
from accounts.mfa_messages import MFA_APP_CODE_NEEDED
from accounts.models import ApiKey, RecoveryCode, TOTPDevice
from common.onboarding import staff_only
from common.permissions import user_has_capability


class ApiKeyForm(forms.Form):
    name = forms.CharField(
        max_length=ApiKey._meta.get_field("name").max_length,
        help_text="What will use this key, e.g. the machine or plugin.",
    )
    days = forms.IntegerField(
        label="Expires after (days)",
        min_value=1,
        max_value=MAX_LIFETIME_DAYS,
        initial=DEFAULT_LIFETIME_DAYS,
    )
    code = forms.CharField(
        label="Authentication code",
        widget=forms.TextInput(
            attrs={"inputmode": "numeric", "autocomplete": "one-time-code"}
        ),
    )


def _visible_keys(user):
    keys = ApiKey.objects.select_related("user")
    if user.is_superuser or user_has_capability(user, "staff.manage"):
        return keys
    return keys.filter(user=user)


@sensitive_variables("secret")
def _issue(request, form, device):
    """The new secret, or None with the reason added to ``form``."""
    code = form.cleaned_data["code"]
    if RecoveryCode.looks_like(code):
        form.add_error("code", MFA_APP_CODE_NEEDED)
        return None
    if device.consume_code(code) is None:
        form.add_error("code", "That code is not valid. Wait for the next one.")
        return None
    try:
        _, secret = create_key(
            request.user, form.cleaned_data["name"], form.cleaned_data["days"]
        )
    except KeyRefused as refusal:
        form.add_error(None, str(refusal))
        return None
    return secret


@sensitive_post_parameters("code")
@sensitive_variables("secret")
@never_cache
@staff_only
def api_keys(request):
    user = request.user
    eligible = may_hold_keys(user)
    device = TOTPDevice.active_for(user) if eligible else None
    form, secret = ApiKeyForm(), None
    if request.method == "POST":
        if device is None:
            raise PermissionDenied
        form = ApiKeyForm(request.POST)
        if form.is_valid():
            secret = _issue(request, form, device)
            if secret:
                form = ApiKeyForm()
    context = admin.site.each_context(request)
    context.update(
        {
            "title": "API keys",
            "form": form,
            "secret": secret,
            "eligible": eligible,
            "has_mfa": device is not None,
            "keys": _visible_keys(user),
            "now": timezone.now(),
        }
    )
    return render(request, "backoffice/api_keys.html", context)


@require_POST
@staff_only
def api_key_revoke(request, pk):
    key = get_object_or_404(_visible_keys(request.user), pk=pk)
    revoke_key(key, request.user)
    messages.success(request, f"Revoked {key}.")
    return redirect("backoffice:api_keys")
