from django import template

from common.permissions import user_has_capability

register = template.Library()


@register.simple_tag
def user_can(user, capability):
    """Whether ``user`` holds ``capability`` (superuser bypass included)."""
    return bool(getattr(user, "is_superuser", False)) or user_has_capability(
        user, capability
    )
