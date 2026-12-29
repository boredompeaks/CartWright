from rest_framework.throttling import SimpleRateThrottle


class FailureThrottle(SimpleRateThrottle):
    """A per-client budget charged only for failed attempts.

    ``blocked`` before checking a credential, ``record_failure`` after refusing
    it, so honest traffic never spends the budget.
    """

    def get_cache_key(self, request, view):
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }

    def _window(self, request):
        """(key, now, history) for this ident, history pruned to the window."""
        key = self.get_cache_key(request, None)
        now = self.timer()
        history = self.cache.get(key, [])
        while history and history[-1] <= now - self.duration:
            history.pop()
        return key, now, history

    def blocked(self, request):
        """True when this ident has spent its failed-attempt budget."""
        if self.rate is None:
            return False
        _, _, history = self._window(request)
        return len(history) >= self.num_requests

    def record_failure(self, request):
        if self.rate is None:
            return
        key, now, history = self._window(request)
        history.insert(0, now)
        self.cache.set(key, history, self.duration)
