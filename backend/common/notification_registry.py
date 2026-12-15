"""Notification handler registry and the audit-category vocabulary.

Dependency-free leaf: ``common.models`` and ``common.notifications`` both
import it, so it must never import either back. Registration state lives here
as module objects; ``common.notifications`` imports the same names back, so
dict identity is shared with every existing caller.
"""

from collections.abc import Callable
from dataclasses import dataclass

from django.db import models


class AuditCategory(models.TextChoices):
    """The audit-trail category vocabulary; ``AuditEvent.Category`` is this enum."""

    ORDER = "order", "Order"
    PAYMENT = "payment", "Payment"
    AUTH = "auth", "Authentication"
    CATALOGUE = "catalogue", "Catalogue"
    STAFF = "staff", "Staff"


def template_name_for_event(event_type):
    """Template by convention: ``emails/<event with dots as underscores>.txt``."""
    return str(event_type).replace(".", "_")


@dataclass(frozen=True)
class NotificationHandlerRegistration:
    """One registered handler: callable, its channels, and audit category."""

    event: str
    handler: Callable
    channels: tuple = ("email",)
    category: str | None = None
    template: str | None = None
    terminal_scrub_keys: tuple = ()

    @property
    def template_name(self):
        return self.template or template_name_for_event(self.event)


# String-keyed registry: a new module registers from its AppConfig.ready()
# with zero edits to core handlers or enqueue sites.
_NOTIFICATION_HANDLERS: dict[str, NotificationHandlerRegistration] = {}


def _derived_category(event_name):
    try:
        return str(AuditCategory(event_name.split(".", 1)[0]))
    except (ValueError, AttributeError):
        return None


def get_handler_registration(event):
    return _NOTIFICATION_HANDLERS.get(str(event))


def registered_notification_handlers():
    """All registrations, in registration order."""
    return tuple(_NOTIFICATION_HANDLERS.values())


def category_for_event(event):
    """Registry category for ``event``, else its prefix category, else None."""
    entry = get_handler_registration(event)
    if entry is not None and entry.category:
        return entry.category
    derived = _derived_category(str(event))
    if derived is not None:
        return derived
    return entry.category if entry is not None else None
