"""``Authorization: Api-Key <key>``, honoured only by views that opt in.

Every other view refuses a request that carries one, through
``RefuseStrayApiKeyMiddleware``; it is never served as anonymous.
"""

from functools import wraps

from django.http import JsonResponse
from django.utils import timezone
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.decorators import authentication_classes, permission_classes
from rest_framework.exceptions import (
    AuthenticationFailed,
    PermissionDenied,
    Throttled,
)
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.settings import api_settings

from common.dry_run import is_dry_run
from common.gateway_mode import install_mode
from common.permissions import user_has_capability
from common.roles import KEY_SCOPES
from common.throttling import FailureThrottle

from .api_keys import (
    LAST_USED_GRANULARITY,
    key_digest,
    may_hold_keys,
    record_refusal,
    record_use,
)
from .models import ApiKey

HEADER_SCHEMES = (b"api-key", b"apikey")


VIEW_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")


class ApiKeyFailureThrottle(FailureThrottle):
    scope = "api-key-failure"

    rate = "10/min"


def _key_header(request):
    """The split ``Authorization`` header when it offers an API key, else None."""
    parts = get_authorization_header(request).split()
    if parts and parts[0].lower() in HEADER_SCHEMES:
        return parts
    return None


def _find_key(parts):
    """The row a header names, usable or not."""
    if len(parts) != 2:
        return None
    return (
        ApiKey.objects.select_related("user")
        .filter(digest=key_digest(parts[1]))
        .first()
    )


def _refusal(key):
    """Why ``key`` cannot be used now, or None. Recorded, never told the caller."""
    if key.revoked_at is not None:
        return "revoked"
    if key.expires_at <= timezone.now():
        return "expired"
    if not may_hold_keys(key.user):
        return "owner"
    if key.mode and key.mode != install_mode():
        return "mode"
    return None


def _touch(key):
    """Coarse on purpose: at most one write per key per interval."""
    now = timezone.now()
    if key.last_used_at is None or now - key.last_used_at >= LAST_USED_GRANULARITY:
        ApiKey.objects.filter(pk=key.pk).update(last_used_at=now)


class ApiKeyAuthentication(BaseAuthentication):
    def authenticate(self, request):
        parts = _key_header(request)
        if parts is None:
            return None
        # The key is checked first, so other people's bad keys on a shared
        # address cannot lock a good one out.
        key = _find_key(parts)
        refusal = None if key is None else _refusal(key)
        if key is None or refusal:
            failures = ApiKeyFailureThrottle()
            if failures.blocked(request):
                raise Throttled(failures.duration)
            failures.record_failure(request)
            if refusal:
                record_refusal(key, refusal, request)
            # One answer for unknown, expired, revoked and ineligible.
            raise AuthenticationFailed("Invalid API key.")
        _touch(key)
        # Read by user_has_capability and the audit trail, wherever the user goes.
        key.user.acting_api_key = key
        return key.user, key


# Any usable key may read what everyone may.
PUBLIC = "public"


class KeyScopePermission(BasePermission):
    """Holds a key to the scope its route declares; other callers pass through."""

    scopes: dict[str, str] = {}

    def has_permission(self, request, view):
        key = request.auth
        if not isinstance(key, ApiKey):
            return True
        method = "GET" if request.method == "HEAD" else request.method
        scope = self.scopes.get(method)
        if scope == PUBLIC:
            return True
        if scope is None:
            reason, message = "method", "API keys cannot do this."
        elif scope not in key.capabilities:
            reason, message = "scope", f"This API key lacks the {scope} scope."
        elif not user_has_capability(request.user, scope):
            reason, message = "role", "Your role does not allow this."
        else:
            return True
        record_refusal(key, reason, request)
        raise PermissionDenied(message)


def _takes_keys(view):
    """Both halves are needed: a route that reads keys but declares no scope
    would give every key everything."""
    return ApiKeyAuthentication in view.authentication_classes and any(
        isinstance(gate, type) and issubclass(gate, KeyScopePermission)
        for gate in view.permission_classes
    )


class RefuseStrayApiKeyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if _key_header(request) is None:
            return None
        view = getattr(view_func, "cls", None)
        if view and _takes_keys(view):
            return None
        return JsonResponse(
            {
                "error": "API keys are not accepted here.",
                "code": "not_authenticated",
                "details": {},
            },
            status=401,
        )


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


def accepts_api_key(scope=None, **by_method):
    """Let an ``@api_view`` function take keys that have ``scope``.

    ``@accepts_api_key("orders.read")`` covers every method of the view;
    ``@accepts_api_key(GET=PUBLIC, POST="products.write")`` names each one, and
    a method left out refuses keys. Goes directly under ``@api_view``. A write is
    recorded after permission and throttle checks have passed. Every
    write route a key can reach comes through here, so this is where a preview the
    route cannot give is refused.
    """
    scopes = by_method or dict.fromkeys(VIEW_METHODS, scope)
    for declared in scopes.values():
        if declared != PUBLIC and declared not in KEY_SCOPES:
            raise ValueError(f"{declared!r} is not a scope a key can have")

    def decorator(view):
        @wraps(view)
        def handler(request, *args, **kwargs):
            if request.method not in SAFE_METHODS:
                preview = is_dry_run(view, request)
                if isinstance(request.auth, ApiKey) and not preview:
                    record_use(request)
            return view(request, *args, **kwargs)

        gate = type("KeyScope", (KeyScopePermission,), {"scopes": scopes})
        declared = getattr(
            view, "permission_classes", api_settings.DEFAULT_PERMISSION_CLASSES
        )
        permission_classes([gate, *declared])(handler)
        defaults = api_settings.DEFAULT_AUTHENTICATION_CLASSES
        # After JWT, before the CSRF gate, which a header credential does not need.
        return authentication_classes(
            [defaults[0], ApiKeyAuthentication, *defaults[1:]]
        )(handler)

    return decorator
