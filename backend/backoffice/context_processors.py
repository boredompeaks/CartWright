"""Template context for the staff theme and setup-guide hint."""


def backoffice_theme(request) -> dict:
    prefs = getattr(request, "staff_preferences", None)
    if prefs is None:
        return {"backoffice_theme": "auto", "backoffice_wizard_incomplete": False}
    return {
        "backoffice_theme": prefs.theme,
        "backoffice_wizard_incomplete": (
            prefs.onboarding_completed_at is None and not prefs.ui_state.get("skipped")
        ),
    }
