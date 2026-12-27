"""Template context for the staff theme and setup-guide hint."""

from common.roles import CAPABILITY_ROLES

from .capability_labels import (
    ACTION_LABELS,
    KIND_LABELS,
    capability_label,
)
from .onboarding_steps import is_setup_capable


def backoffice_theme(request) -> dict:
    labels = {
        "backoffice_capability_labels": {
            capability: capability_label(capability) for capability in CAPABILITY_ROLES
        },
        "backoffice_action_labels": ACTION_LABELS,
        "backoffice_kind_labels": KIND_LABELS,
    }
    prefs = getattr(request, "staff_preferences", None)
    if prefs is None:
        return {
            "backoffice_theme": "auto",
            "backoffice_wizard_incomplete": False,
            "backoffice_setup_active": False,
            **labels,
        }
    dismissed = bool(prefs.row is not None and prefs.row.setup_dismissed_at is not None)
    incomplete = (
        prefs.onboarding_completed_at is None
        and not prefs.ui_state.get("skipped")
        and not dismissed
    )
    return {
        "backoffice_theme": prefs.theme,
        "backoffice_wizard_incomplete": incomplete,
        "backoffice_setup_active": incomplete
        and is_setup_capable(getattr(request, "user", None)),
        **labels,
    }
