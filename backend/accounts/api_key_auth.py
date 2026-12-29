"""``Authorization: Api-Key <key>``, honoured only by views that opt in.

Every other view does not run this authenticator, so a key is anonymous there:
opting in is the only way to accept one.
"""

from functools import wraps

from django.conf import settings
from django.utils import timezone
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.decorators import authentication_classes
from rest_framework.exceptions import AuthenticationFailed, Throttled
from rest_framework.permissions import SAFE_METHODS
from rest_framework.settings import api_settings

from common.throttling import FailureThrottle

from .api_keys import LAST_USED_GRANULARITY, key_digest, may_hold_keys, record_use
from .models import ApiKey

HEADER_SCHEME = b"api-key"


class ApiKeyFailureThrottle(FailureThrottle):
    scope = "api-key-failure"

    def get_rate(self):
        return settings.API_KEY_FAILURE_THROTTLE_RATE or None


def _usable_key(parts):
    if len(parts) != 2:
        return None
    key = (
        ApiKey.objects.select_related("user")
        .filter(
            digest=key_digest(parts[1]),
            revoked_at__isnull=True,
            expires_at__gt=timezone.now(),
            scopes__isnull=True,
        )
        .first()
    )
    if key is None or not may_hold_keys(key.user):
        return None
    return key


def _touch(key):
    """Coarse on purpose: at most one write per key per interval."""
    now = timezone.now()
    if key.last_used_at is None or now - key.last_used_at >= LAST_USED_GRANULARITY:
        ApiKey.objects.filter(pk=key.pk).update(last_used_at=now)


class ApiKeyAuthentication(BaseAuthentication):
    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if not parts or parts[0].lower() != HEADER_SCHEME:
            return None
        failures = ApiKeyFailureThrottle()
        if failures.blocked(request):
            raise Throttled(failures.duration)
        key = _usable_key(parts)
        if key is None:
            failures.record_failure(request)
            # One answer for unknown, expired, revoked and ineligible.
            raise AuthenticationFailed("Invalid API key.")
        _touch(key)
        return key.user, key


class ApiKeyScheme(OpenApiAuthenticationExtension):
    target_class = ApiKeyAuthentication
    name = "apiKeyAuth"

    def get_security_definition(self, auto_schema):
        return {
            "type": "apiKey",
            "in": "header",
            "name": "Authorization",
            "description": "A staff API key, sent as `Api-Key <key>`.",
        }


def accepts_api_key(view):
    """Let an ``@api_view`` function take a key, and audit what keys write.

    Goes directly under ``@api_view``. The record is made after permission and
    throttle checks have passed.
    """

    @wraps(view)
    def handler(request, *args, **kwargs):
        if isinstance(request.auth, ApiKey) and request.method not in SAFE_METHODS:
            record_use(request)
        return view(request, *args, **kwargs)

    defaults = api_settings.DEFAULT_AUTHENTICATION_CLASSES
    # After JWT, before the CSRF gate, which a header credential does not need.
    return authentication_classes([defaults[0], ApiKeyAuthentication, *defaults[1:]])(
        handler
    )
