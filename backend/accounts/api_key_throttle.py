"""Per-key request budget, in a leaf DRF can import while it configures itself."""

from rest_framework.throttling import SimpleRateThrottle


class ApiKeyThrottle(SimpleRateThrottle):
    scope = "api_key"

    def get_cache_key(self, request, view):
        key = request.auth
        if not getattr(key, "requires_idempotency_key", False):
            return None
        return self.cache_format % {"scope": self.scope, "ident": key.pk}
