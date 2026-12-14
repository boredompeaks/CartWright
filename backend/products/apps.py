from django.apps import AppConfig


class ProductConfig(AppConfig):
    name = "products"

    def ready(self):
        from .notifications import register as register_notifications

        register_notifications()
