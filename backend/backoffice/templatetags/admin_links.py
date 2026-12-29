"""Template helpers that build Django-admin URLs without raising in templates."""

from urllib.parse import urlencode

from django import template
from django.apps import apps
from django.db.models import Model
from django.urls import NoReverseMatch, reverse

register = template.Library()


def _resolve_model(model_or_label):
    if isinstance(model_or_label, str):
        try:
            return apps.get_model(model_or_label)
        except (LookupError, ValueError):
            return None
    if isinstance(model_or_label, Model):
        return type(model_or_label)
    if isinstance(model_or_label, type) and issubclass(model_or_label, Model):
        return model_or_label
    return None


@register.simple_tag
def admin_list_url(model_or_label, **filters):
    model = _resolve_model(model_or_label)
    if model is None:
        return ""
    opts = model._meta
    try:
        url = reverse(f"admin:{opts.app_label}_{opts.model_name}_changelist")
    except (LookupError, NoReverseMatch):
        return ""
    if not filters:
        return url
    return f"{url}?{urlencode(filters, doseq=True)}"


@register.simple_tag
def admin_object_url(obj):
    opts = getattr(obj, "_meta", None)
    if opts is None or getattr(obj, "pk", None) is None:
        return ""
    try:
        return reverse(
            f"admin:{opts.app_label}_{opts.model_name}_change", args=[obj.pk]
        )
    except (LookupError, NoReverseMatch):
        return ""


@register.simple_tag
def admin_add_url(model_or_label):
    model = _resolve_model(model_or_label)
    if model is None:
        return ""
    opts = model._meta
    try:
        return reverse(f"admin:{opts.app_label}_{opts.model_name}_add")
    except (LookupError, NoReverseMatch):
        return ""
