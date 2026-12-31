from django import forms
from django.conf import settings
from django.utils.translation import check_for_language

from .models import THEME_CHOICES
from .timezones import is_valid_timezone
from .widgets import SearchableTimezoneWidget


class PreferencesForm(forms.Form):
    timezone = forms.CharField(
        label="Time zone",
        required=False,
        widget=SearchableTimezoneWidget(),
        help_text="Time zone used to show dates and times to you. "
        "Leave blank to use the store's time zone (each export always uses "
        "the store time zone).",
    )
    language = forms.ChoiceField(
        label="Language",
        required=False,
        choices=(),
        help_text="Language used for admin screens and messages. "
        "Leave as default to use the store's language.",
    )
    theme = forms.ChoiceField(
        label="Theme",
        choices=THEME_CHOICES,
        help_text="System follows your device's light or dark setting.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["language"].choices = [("", "Use default")] + list(
            settings.ADMIN_LANGUAGES
        )

    def clean_timezone(self) -> str:
        value = (self.cleaned_data.get("timezone") or "").strip()
        if value and not is_valid_timezone(value):
            raise forms.ValidationError("Unknown time zone.")
        return value

    def clean_language(self) -> str:
        value = self.cleaned_data.get("language") or ""
        if value and not check_for_language(value):
            raise forms.ValidationError("Unsupported language.")
        return value
