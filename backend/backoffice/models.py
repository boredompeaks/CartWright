"""Per-staff preferences and onboarding state for the admin backoffice."""

from django.conf import settings
from django.db import models

THEME_CHOICES = (
    ("auto", "System"),
    ("light", "Light"),
    ("dark", "Dark"),
)


class StaffPreference(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_preference",
    )
    # Blank means "use the site default" (settings.TIME_ZONE / LANGUAGE_CODE).
    timezone = models.CharField(max_length=64, blank=True, default="")
    language = models.CharField(max_length=16, blank=True, default="")
    theme = models.CharField(max_length=8, choices=THEME_CHOICES, default="auto")
    onboarding_completed_at = models.DateTimeField(null=True, blank=True)
    setup_dismissed_at = models.DateTimeField(null=True, blank=True)
    wizard_step = models.CharField(max_length=64, blank=True, default="")
    tooltips_seen = models.JSONField(default=list, blank=True)
    ui_state = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"Preferences for {self.user_id}"
