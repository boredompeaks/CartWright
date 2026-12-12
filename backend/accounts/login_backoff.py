import hashlib
import math
import time

from django.conf import settings
from django.core.cache import cache as default_cache


def submitted_username(data):
    # Non-dict bodies have no username. DRF's CharField trims whitespace
    # before authenticating, so the bucket key uses that trimmed name.
    payload = data if isinstance(data, dict) else {}
    return str(payload.get("username", "") or "").strip()


class AccountLoginBackoff:
    """Progressive per-account delay after repeated failed logins.

    Cache-only, following AdminLoginThrottle's history shape: newest-first
    failure timestamps pruned to the window; past the threshold the delay
    doubles per further failure, capped. Keyed by the submitted username
    (hashed, existence-independent) so unknown and known accounts behind
    the same failure count get the same refusal.
    """

    cache = default_cache
    timer = time.time

    def cache_key(self, username):
        digest = hashlib.sha256(username.encode("utf-8")).hexdigest()
        return f"account_login_backoff:{digest}"

    def _window(self, username):
        window = settings.ACCOUNT_LOGIN_BACKOFF_WINDOW_SECONDS
        now = self.timer()
        history = list(self.cache.get(self.cache_key(username), []))
        while history and history[-1] <= now - window:
            history.pop()
        return now, history

    def _delay(self, failures):
        seconds = settings.ACCOUNT_LOGIN_BACKOFF_BASE_SECONDS * (
            2 ** (failures - settings.ACCOUNT_LOGIN_BACKOFF_THRESHOLD - 1)
        )
        return min(seconds, settings.ACCOUNT_LOGIN_BACKOFF_MAX_SECONDS)

    def retry_after(self, username):
        """Seconds until this account may try again; 0 when not backed off."""
        if not username:
            return 0
        now, history = self._window(username)
        if len(history) <= settings.ACCOUNT_LOGIN_BACKOFF_THRESHOLD:
            return 0
        remaining = history[0] + self._delay(len(history)) - now
        return int(math.ceil(remaining)) if remaining > 0 else 0

    def record_failure(self, username):
        if not username:
            return
        _, history = self._window(username)
        history.insert(0, self.timer())
        timeout = (
            settings.ACCOUNT_LOGIN_BACKOFF_WINDOW_SECONDS
            + settings.ACCOUNT_LOGIN_BACKOFF_MAX_SECONDS
        )
        self.cache.set(self.cache_key(username), history, timeout)

    def record_success(self, username):
        if username:
            self.cache.delete(self.cache_key(username))
