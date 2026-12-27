"""Resolution of a staff user's preferences without writing on read."""

from datetime import datetime
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.utils.translation import check_for_language

from .models import THEME_CHOICES, StaffPreference

_VALID_THEMES = frozenset(value for value, _ in THEME_CHOICES)


class ResolvedPreferences(NamedTuple):
    timezone: str
    language: str
    theme: str
    onboarding_completed_at: datetime | None
    wizard_step: str
    tooltips_seen: tuple[str, ...]
    ui_state: dict[str, Any]
    row: StaffPreference | None


def _resolved_timezone(raw: str) -> str:
    candidate = (raw or "").strip() or settings.TIME_ZONE
    try:
        ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError):
        return settings.TIME_ZONE
    return candidate


def _resolved_language(raw: str) -> str:
    candidate = (raw or "").strip() or settings.LANGUAGE_CODE
    return candidate if check_for_language(candidate) else settings.LANGUAGE_CODE


def resolve_preferences(user: Any) -> ResolvedPreferences:
    """Read-only resolution: a missing or invalid stored value falls back to
    the site default; no row is ever created here."""
    row = StaffPreference.objects.filter(user_id=user.pk).first()
    return ResolvedPreferences(
        timezone=_resolved_timezone(row.timezone if row else ""),
        language=_resolved_language(row.language if row else ""),
        theme=(row.theme if row and row.theme in _VALID_THEMES else "auto"),
        onboarding_completed_at=row.onboarding_completed_at if row else None,
        wizard_step=row.wizard_step if row else "",
        tooltips_seen=tuple(row.tooltips_seen or ()) if row else (),
        ui_state=dict(row.ui_state or {}) if row else {},
        row=row,
    )


def get_or_create_preferences(user: Any) -> StaffPreference:
    """Mutation path only: lazily create the row the first time it is needed."""
    row, _ = StaffPreference.objects.get_or_create(user=user)
    return row
