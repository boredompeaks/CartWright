"""Contextual, dismissible admin help tooltips."""

from django import template
from django.utils.html import format_html

register = template.Library()


@register.simple_tag(takes_context=True)
def help_tip(context, key, text):
    """Render a dismissible tip trigger unless staff already dismissed ``key``."""
    request = context.get("request")
    prefs = getattr(request, "staff_preferences", None)
    seen = getattr(prefs, "tooltips_seen", ()) or ()
    if key in seen:
        return ""
    return format_html(
        '<span class="bo-tip" data-bo-tip-key="{}" data-bo-tip="{}" '
        'tabindex="0" role="note" aria-label="{}">?</span>',
        key,
        text,
        text,
    )
