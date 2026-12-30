"""Staff pages for API keys: create and revoke your own; ``staff.manage``
holders may also list and revoke other people's. Secrets are never stored, so
nobody can see one after it is shown."""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from accounts.api_keys import (
    DEFAULT_LIFETIME_DAYS,
    MAX_LIFETIME_DAYS,
    CodeRefused,
    KeyRefused,
    create_key_with_code,
    key_status,
    may_hold_keys,
    revoke_key,
    visible_keys,
)
from accounts.models import ApiKey, TOTPDevice
from common.onboarding import staff_only
from common.permissions import user_has_capability
from common.roles import KEY_SCOPE_NOTES, KEY_SCOPES

from .capability_labels import capability_label


def _scope_choice(scope):
    label, note = capability_label(scope), KEY_SCOPE_NOTES.get(scope)
    return f"{label} ({note})" if note else label


class ApiKeyForm(forms.Form):
    """Offers only the scopes ``user``'s own roles allow, none of them chosen."""

    def __init__(self, user, data=None):
        super().__init__(data)
        self.fields["scopes"].choices = [
            (scope, _scope_choice(scope))
            for scope in sorted(KEY_SCOPES)
            if user_has_capability(user, scope)
        ]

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
    scopes = forms.MultipleChoiceField(
        label="What this key may do",
        widget=forms.CheckboxSelectMultiple,
        help_text="Choose the least it needs.",
    )
    refund_limit = forms.DecimalField(
        label="Most it may refund at once",
        required=False,
        max_digits=10,
        decimal_places=2,
        help_text="Only for a key that issues refunds, in the store's currency.",
    )
    refund_daily_limit = forms.DecimalField(
        label="Most it may refund in 24 hours",
        required=False,
        max_digits=10,
        decimal_places=2,
    )
    code = forms.CharField(
        label="Authentication code",
        widget=forms.TextInput(
            attrs={"inputmode": "numeric", "autocomplete": "one-time-code"}
        ),
    )


@sensitive_variables("secret", "fields")
def _issue(request, form):
    """The new secret, or None with the reason added to ``form``."""
    fields = form.cleaned_data
    try:
        _, secret = create_key_with_code(request.user, **fields)
    except KeyRefused as refusal:
        form.add_error(
            "code" if isinstance(refusal, CodeRefused) else None, refusal.message
        )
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
    form, secret = ApiKeyForm(user), None
    if request.method == "POST":
        if device is None:
            raise PermissionDenied
        form = ApiKeyForm(user, request.POST)
        if form.is_valid():
            secret = _issue(request, form)
            if secret:
                form = ApiKeyForm(user)
    keys = list(visible_keys(user))
    for key in keys:
        key.labels = [capability_label(scope) for scope in sorted(key.granted_scopes)]
        key.status = key_status(key)
    context = admin.site.each_context(request)
    context.update(
        {
            "title": "API keys",
            "form": form,
            "secret": secret,
            "eligible": eligible,
            "has_mfa": device is not None,
            "keys": keys,
        }
    )
    return render(request, "backoffice/api_keys.html", context)


@require_POST
@staff_only
def api_key_revoke(request, pk):
    key = get_object_or_404(visible_keys(request.user), pk=pk)
    revoke_key(key, request.user)
    messages.success(request, f"Revoked {key}.")
    return redirect("backoffice:api_keys")
