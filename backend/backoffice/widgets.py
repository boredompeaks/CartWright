"""Searchable timezone input: a text field backed by a native <datalist>."""

from zoneinfo import available_timezones

from django import forms
from django.utils.html import format_html, format_html_join


class SearchableTimezoneWidget(forms.TextInput):
    """Native type-to-search over IANA zone names; no JS, CSP-safe."""

    def __init__(self, attrs=None):
        defaults = {
            "placeholder": "Start typing a time zone",
            "autocomplete": "off",
        }
        super().__init__({**defaults, **(attrs or {})})

    def render(self, name, value, attrs=None, renderer=None):
        attrs = dict(attrs or {})
        list_id = f"{attrs.get('id') or f'id_{name}'}_timezones"
        attrs["list"] = list_id
        input_html = super().render(name, value, attrs=attrs, renderer=renderer)
        options = format_html_join(
            "",
            '<option value="{}"></option>',
            ((zone,) for zone in sorted(available_timezones())),
        )
        return format_html(
            '{}<datalist id="{}">{}</datalist>', input_html, list_id, options
        )
