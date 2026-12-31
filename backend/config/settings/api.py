"""DRF, throttle rates and the OpenAPI schema."""

import os

from config.api_tags import TAGS

from .env import BASE_DIR, _env_bool, _env_int

REST_FRAMEWORK = {
    # Fail closed: DRF's own default is AllowAny, so an endpoint that forgets
    # to declare `permission_classes` is open to anonymous callers. Inverting
    # it makes omission safe and forces every deliberately public view to say
    # so out loud (tests/test_permission_allowlist.py holds that registry
    # closed in both directions).
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        # After JWT, so bearer requests short-circuit and gain no CSRF friction;
        # session-cookie requests are CSRF-checked on unsafe methods.
        "common.authentication.SessionCartCSRFAuthentication",
    ),
    # Envelops DRF exceptions before rendering; the envelope middleware owns only
    # ad-hoc returns, so each response is wrapped once.
    "EXCEPTION_HANDLER": "common.errors.error_envelope_exception_handler",
    # The schema class drf-spectacular registers; without it the generator
    # behind /api/v1/schema/ falls back to DRF's empty default schema.
    "DEFAULT_SCHEMA_CLASS": "config.openapi.EnvelopeAutoSchema",
    # ObjectJSONParser is DRF's JSONParser plus the #72 central guard: a
    # non-object JSON body on a write reads as {} for every endpoint,
    # guarded or not. Form/multipart keep DRF's parsers untouched.
    "DEFAULT_PARSER_CLASSES": [
        "common.parsers.ObjectJSONParser",
        "rest_framework.parsers.FormParser",
        "rest_framework.parsers.MultiPartParser",
    ],
    # Endpoints opt in with a ``throttle_scope``; views without one are
    # unthrottled.
    # ApiKeyThrottle does nothing unless an API key authenticated the request.
    "DEFAULT_THROTTLE_CLASSES": (
        "rest_framework.throttling.ScopedRateThrottle",
        "accounts.api_key_throttle.ApiKeyThrottle",
    ),
    "DEFAULT_THROTTLE_RATES": {
        "coupon": os.getenv("THROTTLE_COUPON_RATE", "10/min"),
        "invoice": os.getenv("THROTTLE_INVOICE_RATE", "30/min"),
        "cart": os.getenv("THROTTLE_CART_RATE", "60/min"),
        # The guest checkout door gets its own budget, independent of the
        # session-cart funnel it terminates (task: T-20261120-006).
        "checkout_guest": os.getenv("THROTTLE_CHECKOUT_GUEST_RATE", "60/min"),
        "auth": os.getenv("THROTTLE_AUTH_RATE", "10/min"),
        # Dedicated scopes, each default tighter than the shared auth budget:
        # separate counters and knobs.
        "register": os.getenv("THROTTLE_REGISTER_RATE", "5/min"),
        "username-probe": os.getenv("THROTTLE_USERNAME_PROBE_RATE", "5/min"),
        # Tighter than auth: each accepted request sends an email.
        "recovery": os.getenv("THROTTLE_RECOVERY_RATE", "5/min"),
        # Guest claim-code recovery mails on a hit, so it carries the same
        # mail-shaped budget, keyed per (IP, email) by its throttle class.
        "guest_recovery": os.getenv("THROTTLE_GUEST_RECOVERY_RATE", "5/min"),
        # Claim presentations; the per-order attempt lockout on the code row
        # is the authority, this only bounds traffic per (IP, order).
        "guest_claim": os.getenv("THROTTLE_GUEST_CLAIM_RATE", "10/min"),
        # Bounds gateway spend and order-id guessing.
        "payment": os.getenv("PAYMENT_THROTTLE_RATE", "10/min"),
        # Guest payment is keyed by client IP plus the presented token, so one
        # credential cannot spend another caller's budget (task: T-20261120-008).
        "guest_payment": os.getenv("THROTTLE_GUEST_PAYMENT_RATE", "10/min"),
        # Verification also needs a token-independent budget: an anonymous
        # caller can vary or omit the guest token to mint a fresh
        # (IP, token) key, so the verify budget is keyed by IP alone
        # (task: T-20261206-002).
        "guest_verify": os.getenv("THROTTLE_GUEST_VERIFY_RATE", "10/min"),
        # Same outbound-mail shape as the recovery bound.
        "restock": os.getenv("THROTTLE_RESTOCK_RATE", "5/min"),
        # Per-(IP + email) budget for anonymous opt-ins; separate from
        # 'restock' so the mail-bomb shape can be tightened independently.
        "restock-guest": os.getenv("THROTTLE_RESTOCK_GUEST_RATE", "5/min"),
        # Signed-unsubscribe POSTs (#241): bounds repeated writes per IP;
        # the signature itself is the authorization.
        "restock-unsubscribe": os.getenv("THROTTLE_RESTOCK_UNSUBSCRIBE_RATE", "10/min"),
        # Server-to-server bursts, not brute force: signature verification is
        # the defence; this only bounds parsing work.
        "webhook": os.getenv("THROTTLE_WEBHOOK_RATE", "120/min"),
        # The anonymous tracking read carries parcel data and its order-number
        # half is enumerable; this bounds enumeration, not authorization.
        "tracking": os.getenv("THROTTLE_TRACKING_RATE", "60/min"),
    },
    # How many reverse proxies stand in front, deciding whose address an
    # anonymous throttle budget keys on. The default trusts nothing and uses
    # REMOTE_ADDR; set it only behind a proxy that appends the real address and
    # overwrites any client-supplied X-Forwarded-For. The deployed chain is
    # client -> Cloudflare edge -> nginx -> gunicorn, so compose sets 2 and
    # nginx resolves the client (backend/deploy/nginx/perfume-api.conf).
    "NUM_PROXIES": max(0, _env_int("NUM_PROXIES", 0)),
}


def _version_from(*candidates):
    """The first readable VERSION stamp among candidates, stripped.

    Loud by design: no stamp anywhere is a packaging error, and silently
    inventing a version is how a schema ships the wrong one. The
    Docker image carries backend/VERSION (copied with the sources); a
    checkout carries the repo-root VERSION."""
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8").strip()
    raise RuntimeError(
        "No VERSION stamp found (looked for: "
        + ", ".join(str(candidate) for candidate in candidates)
        + "); refusing to invent a schema version."
    )


def _repo_version():
    """The release VERSION stamp, so the schema version cannot drift from
    releases. Checkouts read the repo-root VERSION; the Docker image
    (backend/ build context, repo root outside it) carries the committed
    backend/VERSION stamp instead. tests/test_openapi_schema.py pins the
    stamp equal to the repo file, this setting equal to both, and the
    no-stamp case raising -- a bump that misses the stamp fails loudly."""
    return _version_from(BASE_DIR.parent / "VERSION", BASE_DIR / "VERSION")


# The OpenAPI contract (S10). Staff-only (owner-approved default D7): the
# schema enumerates the admin and webhook surface, so schema and both UIs
# require is_staff -- anonymous callers are challenged (401: JWT is the
# first authentication class, so it supplies the Bearer challenge) and
# non-staff authenticated callers are refused (403). V1-only:
# config.openapi.only_v1_endpoints keeps every generation (live endpoint and
# the `spectacular` CLI alike) on the /api/v1/ contract. The
# ErrorEnvelope component documents the one wire shape every error takes
# (common/errors.py); annotated operations reference it directly (S12).
SPECTACULAR_SETTINGS = {
    "TITLE": "Cartwright API",
    "DESCRIPTION": (
        "Store and staff API for Cartwright. All paths start with `/api/v1/` "
        "on your store's host.\n\n"
        "**Sign in**\n\n"
        "- Shoppers: `account/storefront/login/`. Staff: `account/login/`. "
        "Send the token as `Authorization: Bearer <access>`.\n"
        "- Integrations: `Authorization: Api-Key <key>`, on operations that "
        "list it. Operations name the scope a key needs; product list and "
        "detail reads take any key, and product delete refuses keys.\n"
        "- Guests: carts use cookies, so on writes send `X-CSRFToken` with the "
        "value of the `csrftoken` cookie; guest orders use "
        "`X-Guest-Order-Token`. A server-side client over HTTPS must also "
        "send `Origin` or `Referer` with the API's own origin on those writes."
        "\n\n"
        "**Idempotency-Key**: checkout and refunds require it. Staff order, "
        "product and stock writes accept it, and API keys must send it there; "
        "other operations ignore it. Use a new value for each action, and "
        "reuse it only to retry that action.\n\n"
        "**Errors** are `{error, code, details}`; carrier webhooks answer with "
        "no body. Branch on `code`, never on the `error` text, and treat an "
        "unknown `code` by its HTTP status.\n\n"
        "**Money** is a decimal string. The payment `amount` and gateway events "
        "use minor units."
    ),
    "TAGS": TAGS,
    "VERSION": _repo_version(),
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAdminUser"],
    # The schema/UIs are browser pages, so staff reach them with the Django
    # admin session cookie, not a bearer token: JWT stays first (it supplies
    # the 401 challenge for anonymous callers), plain SessionAuthentication
    # recognises the admin session. The DRF default chain cannot do this --
    # its session entry (SessionCartCSRFAuthentication) is a CSRF gate that
    # authenticates nobody. GET-only views, so SessionAuthentication's CSRF
    # enforcement on unsafe methods never engages here.
    "SERVE_AUTHENTICATION": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "PREPROCESSING_HOOKS": ["config.openapi.only_v1_endpoints"],
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "config.openapi.type_blank_string_alternatives",
        "config.openapi.deprecate_aliases",
        "config.openapi.apply_response_notes",
        "config.openapi.optional_response_fields",
    ],
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
    # Redoc search runs in a blob: Web Worker; SECURE_CSP has no worker-src,
    # so the policy blocks it and every search would silently return
    # nothing. Deliberate choice (Devin #251): disable the control rather
    # than ship it broken -- Swagger UI keeps its own filter/search.
    "REDOC_UI_SETTINGS": {"disableSearch": True},
    # Stable, semantic names for enum components that have no model serializer
    # to mint them: without an override the name depends on which serializer
    # happened to emit the choice set first. Existing components are not
    # listed, so their published names cannot change.
    "ENUM_NAME_OVERRIDES": {
        "RefundKindEnum": "orders.models.Refund.Kind",
        "RefundStatusEnum": "orders.models.Refund.Status",
        "PaymentEventOutcomeEnum": "orders.models.PaymentEvent.Outcome",
        "RazorpayWebhookStatusEnum": ["ok", "duplicate"],
    },
    "APPEND_COMPONENTS": {
        "schemas": {
            "ErrorEnvelope": {
                "type": "object",
                "required": ["error", "code", "details"],
                "properties": {
                    "error": {"type": "string"},
                    "code": {"type": "string"},
                    "details": {"type": "object", "additionalProperties": True},
                },
            },
        },
    },
}

# #71 step 1: strict error-envelope mode. When True, ErrorEnvelopeMiddleware
# raises NonEnvelopeErrorResponse instead of rewriting an ad-hoc (or unmatched-
# route) error body, so tests fail at the view site. Default False (rewrite)
# until every ad-hoc site raises a DRF exception; tests opt in per-case.
ERROR_ENVELOPE_STRICT = _env_bool("ERROR_ENVELOPE_STRICT", False)
