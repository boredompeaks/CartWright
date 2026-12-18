"""Boot checks for the notification registry (common.E001/E002 family).

Registered from ``CommonConfig.ready`` (the orders.apps precedent): a boot
whose registered handler template cannot be loaded, or whose declared
channels have no conforming adapter, must fail ``manage.py check`` instead
of failing at drain time with a customer's mail at stake.
"""

from django.core.checks import Error, register
from django.template.loader import get_template

from common.notifications import _CHANNELS, registered_notification_handlers


@register()
def _notification_registry_check(app_configs: object, **kwargs: object) -> list[Error]:
    """Every registered template is loadable; every declared channel conforms."""
    errors = []
    for entry in registered_notification_handlers():
        template_name = f"emails/{entry.template_name}.txt"
        try:
            get_template(template_name)
        except Exception as exc:
            errors.append(
                Error(
                    f"Notification handler for {entry.event!r} declares "
                    f"template {template_name!r} which cannot be loaded "
                    f"({type(exc).__name__}: {exc}).",
                    hint=(
                        "Add the template under templates/emails/ or register "
                        "the handler with template=<name> (order.paid uses "
                        "template='order_confirmation')."
                    ),
                    id="common.E001",
                )
            )
        for channel_name in entry.channels:
            channel = _CHANNELS.get(channel_name)
            if channel is None or not callable(getattr(channel, "send", None)):
                errors.append(
                    Error(
                        f"Notification handler for {entry.event!r} declares "
                        f"channel {channel_name!r} with no conforming adapter "
                        "(name plus callable send(request)).",
                        hint=(
                            "Register an adapter with "
                            "register_notification_channel() from a module, "
                            "or fix the declared channels."
                        ),
                        id="common.E002",
                    )
                )
    for name, channel in _CHANNELS.items():
        problems = []
        if getattr(channel, "name", None) != name:
            problems.append("name does not match its registry key")
        if not callable(getattr(channel, "send", None)):
            problems.append("send is not callable")
        if problems:
            errors.append(
                Error(
                    f"Notification channel {name!r} does not conform: "
                    + "; ".join(problems)
                    + ".",
                    hint="Implement Channel (name, send(request) raising on failure).",
                    id="common.E002",
                )
            )
    return errors
