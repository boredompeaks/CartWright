from django.apps import AppConfig


class ProductConfig(AppConfig):
    name = "products"

    def ready(self):
        from .catalogue import register_cache_invalidation
        from .notifications import register as register_notifications

        register_notifications()
        register_cache_invalidation()
