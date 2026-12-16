from django.apps import AppConfig


class OrdersConfig(AppConfig):
    name = "orders"

    def ready(self):
        # Import is the registration: orders.checks decorates its Error
        # checks with django.core.checks.register when this module loads
        # (the ops.apps precedent).
        from . import checks  # noqa: F401
        from .held_auto_refund import register
        from .notifications import register as register_notifications

        register()
        register_notifications()
