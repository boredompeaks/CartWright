"""Per-key request budget, in a leaf DRF can import while it configures itself."""

from rest_framework.permissions import SAFE_METHODS
from rest_framework.throttling import SimpleRateThrottle


class ApiKeyThrottle(SimpleRateThrottle):
    """Reads and writes spend separate budgets."""

    scope = "api_key"
    # Fixed: a setting read on every request could break them all.
    rate = "120/min"
    write_rate = "60/min"

    def allow_request(self, request, view):
        if request.method not in SAFE_METHODS:
            self.scope = "api_key_write"
            self.num_requests, self.duration = self.parse_rate(self.write_rate)
        return super().allow_request(request, view)

    def get_cache_key(self, request, view):
        key = request.auth
        if not getattr(key, "requires_idempotency_key", False):
            return None
        return self.cache_format % {"scope": self.scope, "ident": key.pk}
