from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from django import forms
from django.conf import settings
from django.utils.translation import check_for_language

from .models import THEME_CHOICES


class PreferencesForm(forms.Form):
    timezone = forms.ChoiceField(
        label="Time zone",
        required=False,
        choices=(),
        help_text="Time zone used for dates and times in the admin. "
        "Leave as default to use the store's time zone.",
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
        self.fields["timezone"].choices = [("", "Use default")] + [
            (name, name) for name in sorted(available_timezones())
        ]
        self.fields["language"].choices = [("", "Use default")] + list(
            settings.LANGUAGES
        )

    def clean_timezone(self) -> str:
        value = self.cleaned_data.get("timezone") or ""
        if value:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                raise forms.ValidationError("Unknown time zone.") from None
        return value

    def clean_language(self) -> str:
        value = self.cleaned_data.get("language") or ""
        if value and not check_for_language(value):
            raise forms.ValidationError("Unsupported language.")
        return value
