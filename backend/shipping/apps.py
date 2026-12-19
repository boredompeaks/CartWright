from django.apps import AppConfig


class ShippingConfig(AppConfig):
    name = "shipping"

    def ready(self) -> None:
        # Import is the registration: shipping.checks decorates its Error
        # checks with django.core.checks.register when this module loads
        # (the orders.apps precedent). The booking hook rides the same
        # ready(): order.sale_committed is emitted on-commit by the shared
        # sale writer, so a carrier booking can never entangle the money
        # transaction itself.
        from orders.lifecycle import ORDER_SALE_COMMITTED, register_lifecycle_hook

        from . import checks  # noqa: F401
        from .booking_hook import book_shipment_on_sale_committed

        register_lifecycle_hook(ORDER_SALE_COMMITTED, book_shipment_on_sale_committed)
