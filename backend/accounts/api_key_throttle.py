"""Per-key request budget, in a leaf DRF can import while it configures itself."""

from rest_framework.throttling import SimpleRateThrottle


class ApiKeyThrottle(SimpleRateThrottle):
    scope = "api_key"
    # Fixed: a setting read on every request could break them all.
    rate = "120/min"

    def get_cache_key(self, request, view):
        key = request.auth
        if not getattr(key, "requires_idempotency_key", False):
            return None
        return self.cache_format % {"scope": self.scope, "ident": key.pk}
