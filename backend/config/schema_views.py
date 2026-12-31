"""Schema and docs-UI views: deploy-scoped schema caching, honest auth errors.

Two findings from the 2026-12-17 load-test triage meet here.

L1 -- 500 on an auth failure. The UI views render only
``TemplateHTMLRenderer``. DRF negotiates content before it authenticates,
so ``Accept: application/json`` raises ``NotAcceptable`` (406) while the
credential is still unresolved; rendering that exception template re-reads
``request.user`` through Django's auth context processor, authentication
runs a second time outside DRF's exception handler and an invalid bearer
token escapes as a 500. ``DocsUIErrorMixin`` resolves the credential before
answering: an auth/permission failure becomes a direct 401/403 response --
the JSON envelope when the client asked for JSON, a small HTML page
otherwise -- and a 406 stays a 406 for a valid or absent credential.

A2 -- uncached generation. ``SpectacularAPIView`` regenerates the whole
OpenAPI document on every request (~1 s CPU, 57 KB). ``CachedSchemaAPIView``
caches the generated document per process. A deploy starts fresh workers,
so a schema change ships with the deploy and a cached document can never
outlive the code that produced it -- invalidation is the deploy, not a TTL.
The cache key carries everything generation reads from the request: the
user's permission fingerprint (drf-spectacular filters operations through
each view's permission classes), the language and the API version. A miss
delegates to the stock view, so the served bytes are the generator's own.
"""

import threading
from urllib.parse import quote

from django.http import HttpResponse, JsonResponse
from django.utils import translation
from django.utils.html import escape
from drf_spectacular.utils import extend_schema_view
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)
from rest_framework import exceptions
from rest_framework.response import Response

from config import api_docs


@extend_schema_view(get=api_docs.schema)
class CachedSchemaAPIView(SpectacularAPIView):
    """Generate the OpenAPI document once per (process, request identity).

    The cache lives for the worker's lifetime: every deploy is a fresh
    process, which is exactly the invalidation boundary the schema has
    (code, URLconf and settings are deployed together). No TTL is involved,
    so a stale document cannot outlive a release.
    """

    # drf-spectacular documents the schema endpoint from the view's
    # ``__doc__``; a subclass docstring would rewrite that operation in the
    # generated contract. Keep the inherited text so the output stays
    # byte-identical to the stock view's.
    __doc__ = SpectacularAPIView.__doc__

    # key -> schema document. Class-level so threads of one worker share it.
    _schema_cache = {}
    _schema_lock = threading.Lock()
    # A client can mint keys with ?version= or ?lang=; keep the cache bounded
    # so that cannot grow a worker's memory without limit. Eviction is safe:
    # the next request for an evicted key simply regenerates.
    _SCHEMA_CACHE_MAX = 64

    @staticmethod
    def _user_fingerprint(user):
        """Everything permission checks can read off the requesting user."""
        if user is None or not user.is_authenticated:
            return None
        return (
            user.pk,
            user.is_active,
            user.is_staff,
            user.is_superuser,
            tuple(sorted(user.groups.values_list("name", flat=True))),
            tuple(sorted(user.get_all_permissions())),
        )

    def _schema_cache_key(self, request, version):
        return (
            type(self).__module__,
            type(self).__qualname__,
            repr(self.urlconf),
            repr(self.patterns),
            repr(self.custom_settings),
            self.generator_class,
            self.serve_public,
            version or "",
            getattr(request, "LANGUAGE_CODE", None) or translation.get_language(),
            request.GET.get("lang") or "",
            request.get_host(),
            self._user_fingerprint(getattr(request, "user", None)),
        )

    def _get_schema_response(self, request):
        version = (
            self.api_version or request.version or self._get_version_parameter(request)
        )
        key = self._schema_cache_key(request, version)
        schema = self._schema_cache.get(key)
        if schema is None:
            with self._schema_lock:
                schema = self._schema_cache.get(key)
                if schema is None:
                    schema = super()._get_schema_response(request).data
                    while len(self._schema_cache) >= self._SCHEMA_CACHE_MAX:
                        self._schema_cache.pop(next(iter(self._schema_cache)))
                    self._schema_cache[key] = schema
        return Response(
            data=schema,
            headers={
                "Content-Disposition": (
                    f'inline; filename="{self._get_filename(request, version)}"'
                ),
                # Staff-only document: keep shared caches out; the server-side
                # cache above is what makes repeat loads cheap.
                "Cache-Control": "private, no-cache",
            },
        )


def _error_page(request, status):
    """Minimal HTML error page; the 401 links to the Django admin login."""
    if status == 401:
        title = "401 Unauthorized"
        message = "Authentication is required to view the API documentation."
        # URL-encode for the next= parameter, then HTML-escape for the
        # attribute: the request path/query is caller-controlled.
        next_url = escape(quote(request.get_full_path()))
        action = f'<p><a href="/admin/login/?next={next_url}">Log in</a></p>'
    else:
        title = f"{status} Forbidden"
        message = "Your account does not have access to the API documentation."
        action = ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f"<title>{title}</title></head><body><h1>{title}</h1>"
        f"<p>{message}</p>{action}</body></html>"
    )


class DocsUIErrorMixin:
    """Answer auth/permission failures without rendering a template.

    Rendering any template with the request in context re-evaluates
    ``request.user``; after a failed authentication that re-runs the failed
    authenticator and turns the intended 401/403 into a 500. These responses
    are built directly, so no template context is ever created.

    ``NotAcceptable`` needs the same care for a different reason: DRF
    negotiates content *before* it authenticates, so an ``Accept`` the
    HTML-only UI cannot satisfy (``application/json``) would otherwise mask
    an invalid credential with a 406 -- and rendering that 406 template
    re-runs the failed authenticator, which is the 500 the triage saw.
    Probing ``request.user`` here resolves the credential first: a real auth
    failure is answered as 401/403, a valid (or absent) credential keeps the
    406.
    """

    def handle_exception(self, exc):
        if isinstance(exc, exceptions.NotAcceptable):
            try:
                # Resolve the credential now: this is the same request.user
                # lookup the template context processor would re-run.
                _ = self.request.user
            except exceptions.APIException as auth_exc:
                exc = auth_exc
            else:
                return super().handle_exception(exc)
        if not isinstance(
            exc,
            (
                exceptions.NotAuthenticated,
                exceptions.AuthenticationFailed,
                exceptions.PermissionDenied,
            ),
        ):
            return super().handle_exception(exc)
        response = super().handle_exception(exc)
        accept = (self.request.META.get("HTTP_ACCEPT") or "").lower()
        if "application/json" in accept:
            http_response = JsonResponse(response.data, status=response.status_code)
        else:
            http_response = HttpResponse(
                _error_page(self.request, response.status_code),
                status=response.status_code,
                content_type="text/html; charset=utf-8",
            )
        for name, value in response.items():
            if name.lower() == "www-authenticate":
                http_response[name] = value
        return http_response


class CachedSchemaSwaggerUIView(DocsUIErrorMixin, SpectacularSwaggerView):
    pass


class CachedSchemaRedocView(DocsUIErrorMixin, SpectacularRedocView):
    pass
