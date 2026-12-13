"""Boot checks for the payment-provider seam (P5), the orders.E001 family.

Registered from ``OrdersConfig.ready`` (the ``ops.apps`` precedent): a boot
whose ``PAYMENT_PROVIDER_ADAPTER`` cannot be loaded, does not conform to
``orders.provider.PROVIDER_ADAPTER_METHODS``, or whose webhook builtins are
missing must fail ``manage.py check`` (and therefore migrate/test boots)
instead of failing later, mid-checkout, when money is already moving. The
existing webhook builtins are asserted present, and (P3) the webhook
registry must still hold those builtins for the core event types.

Messages name the setting and the missing pieces only — never a credential.
A host may deliberately bypass these with ``SILENCED_SYSTEM_CHECKS`` or
``--skip-checks``, exactly as for ops.E001/ops.E002.
"""

from django.conf import settings
from django.core.checks import Error, register
from django.utils.module_loading import import_string

from .provider import PROVIDER_ADAPTER_METHODS

# The webhook surface that exists today: the signature gate and the
# dispatch/handlers behind it. Asserted present so a refactor that deletes
# one fails the boot, not a delivery.
_WEBHOOK_BUILTINS = (
    "_signature_matches",
    "_apply_event",
    "_apply_captured",
    "_apply_refunded",
)


def format_boot_errors(errors):
    """The one startup-refusal message, from the check's own errors.

    ``config.wsgi`` raises this verbatim on a direct web boot (system
    checks do not run there); management-command boots report the same
    ids/messages through ``manage.py check``.
    """
    # task: PR212-delta1 -- the label names the seam(s) that failed, so a
    # shipping-only refusal is not reported as a payment failure.
    families = {error.id.split(".")[0] for error in errors}
    if families == {"orders"}:
        label = "Payment provider"
    elif families == {"shipping"}:
        label = "Shipping provider"
    else:
        label = "Provider"
    return f"{label} preflight failed: " + "; ".join(
        f"{error.id}: {error.msg}" for error in errors
    )


@register()
def _provider_adapter_check(app_configs, **kwargs):
    """The configured adapter must load, conform, and find its webhooks."""
    errors = []

    path = getattr(settings, "PAYMENT_PROVIDER_ADAPTER", "")
    try:
        adapter = import_string(path)()
    except Exception as exc:
        errors.append(
            Error(
                f"PAYMENT_PROVIDER_ADAPTER={path!r} could not be loaded "
                f"({type(exc).__name__}: {exc}); no payment can be taken "
                "until it resolves to a conforming adapter class.",
                hint=(
                    "Point PAYMENT_PROVIDER_ADAPTER at a zero-argument class "
                    "implementing orders.provider.ProviderAdapter (the "
                    "default is orders.provider.RazorpayAdapter)."
                ),
                id="orders.E001",
            )
        )
    else:
        missing = [
            name
            for name in PROVIDER_ADAPTER_METHODS
            if not callable(getattr(adapter, name, None))
        ]
        if missing:
            errors.append(
                Error(
                    "PAYMENT_PROVIDER_ADAPTER="
                    f"{path!r} does not conform to ProviderAdapter; missing "
                    f"or non-callable: {', '.join(missing)}.",
                    hint=(
                        "Implement every method in "
                        "orders.provider.PROVIDER_ADAPTER_METHODS, or point "
                        "PAYMENT_PROVIDER_ADAPTER at a conforming adapter "
                        "(the default is orders.provider.RazorpayAdapter)."
                    ),
                    id="orders.E002",
                )
            )

    # Imported here, not at module scope: this module loads from ready(),
    # before it is safe to drag the webhook module's imports into every boot.
    from . import webhooks

    missing_builtins = [
        name
        for name in _WEBHOOK_BUILTINS
        if not callable(getattr(webhooks, name, None))
    ]
    if missing_builtins:
        errors.append(
            Error(
                "The existing webhook builtins are missing: "
                f"{', '.join(missing_builtins)}; webhook deliveries cannot "
                "be verified or applied until they are restored.",
                hint="Restore the named callables in orders.webhooks.",
                id="orders.E003",
            )
        )

    # P3 displacement guard: the registry must still map each core event
    # type to its builtin handler (identity, not mere presence), so a
    # re-registration that displaces a builtin fails the boot.
    displaced = [
        event_type
        for event_type, handler in webhooks._CORE_WEBHOOK_HANDLERS.items()
        if webhooks.WEBHOOK_HANDLERS.get(event_type) is not handler
    ]
    if displaced:
        errors.append(
            Error(
                "The core webhook handlers are displaced: "
                f"{', '.join(displaced)}; webhook deliveries cannot be "
                "verified or applied until they are restored.",
                hint="Restore the core webhook handlers in orders.webhooks.",
                id="orders.E003",
            )
        )
    return errors
