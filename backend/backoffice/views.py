"""Staff preferences, onboarding wizard and tooltip dismissal views."""

import json

from django.contrib import admin, messages
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from common.onboarding import staff_only
from common.permissions import get_user_roles

from .forms import PreferencesForm
from .onboarding_steps import role_context, steps_for_user
from .preferences import get_or_create_preferences, resolve_preferences

MAX_TOOLTIP_KEY_LENGTH = 64


@staff_only
def preferences(request):
    prefs = resolve_preferences(request.user)
    if request.method == "POST":
        form = PreferencesForm(request.POST)
        if form.is_valid():
            row = get_or_create_preferences(request.user)
            row.timezone = form.cleaned_data["timezone"]
            row.language = form.cleaned_data["language"]
            row.theme = form.cleaned_data["theme"]
            row.save(update_fields=["timezone", "language", "theme", "updated_at"])
            messages.success(request, "Preferences saved.")
            return redirect("backoffice:preferences")
    else:
        row = prefs.row
        form = PreferencesForm(
            initial={
                "timezone": row.timezone if row else "",
                "language": row.language if row else "",
                "theme": prefs.theme,
            }
        )
    context = admin.site.each_context(request)
    context.update(
        {
            "title": "Preferences",
            "form": form,
            "resolved": prefs,
            "roles": sorted(get_user_roles(request.user)),
            "is_superuser": request.user.is_superuser,
        }
    )
    return render(request, "backoffice/preferences.html", context)


@staff_only
def wizard(request):
    user = request.user
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "complete":
            key = request.POST.get("step", "")
            if key not in {step.key for step in steps_for_user(user)}:
                return HttpResponseBadRequest("Unknown onboarding step.")
            row = get_or_create_preferences(user)
            state = dict(row.ui_state or {})
            completed = list(state.get("completed") or [])
            if key not in completed:
                completed.append(key)
            state["completed"] = completed
            row.ui_state = state
            row.save(update_fields=["ui_state", "updated_at"])
        elif action == "skip":
            row = get_or_create_preferences(user)
            state = dict(row.ui_state or {})
            state["skipped"] = True
            row.ui_state = state
            row.save(update_fields=["ui_state", "updated_at"])
        elif action == "finish":
            row = get_or_create_preferences(user)
            row.onboarding_completed_at = timezone.now()
            row.save(update_fields=["onboarding_completed_at", "updated_at"])
        else:
            return HttpResponseBadRequest("Unknown onboarding action.")
        return redirect("backoffice:wizard")

    prefs = resolve_preferences(user)
    context = admin.site.each_context(request)
    context.update(
        {
            "title": "Setup guide",
            "steps": steps_for_user(user),
            "onboarding_completed_at": prefs.onboarding_completed_at,
            "skipped": bool(prefs.ui_state.get("skipped")),
            **role_context(user),
        }
    )
    return render(request, "backoffice/wizard.html", context)


@staff_only
@require_POST
def tooltip_dismiss(request):
    if request.content_type == "application/json":
        try:
            payload = json.loads(request.body or b"{}")
        except (ValueError, TypeError):
            return HttpResponseBadRequest("Invalid JSON.")
        key = payload.get("key") if isinstance(payload, dict) else None
    else:
        key = request.POST.get("key")
    if not isinstance(key, str):
        return HttpResponseBadRequest("A tooltip key is required.")
    key = key.strip()
    if not key or len(key) > MAX_TOOLTIP_KEY_LENGTH:
        return HttpResponseBadRequest("Invalid tooltip key.")

    row = get_or_create_preferences(request.user)
    seen = list(row.tooltips_seen or [])
    if key not in seen:
        seen.append(key)
        row.tooltips_seen = seen
        row.save(update_fields=["tooltips_seen", "updated_at"])
    return JsonResponse({"ok": True, "key": key, "tooltips_seen": seen})
