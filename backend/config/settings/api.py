"""DRF, throttle rates and the OpenAPI schema."""

import os

from .env import BASE_DIR, _env_bool, _env_int

REST_FRAMEWORK = {
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "common.authentication.SessionCartCSRFAuthentication",
    ),
    "EXCEPTION_HANDLER": "common.errors.error_envelope_exception_handler",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_PARSER_CLASSES": [
        "common.parsers.ObjectJSONParser",
        "rest_framework.parsers.FormParser",
        "rest_framework.parsers.MultiPartParser",
    ],
    "DEFAULT_THROTTLE_CLASSES": ("rest_framework.throttling.ScopedRateThrottle",),
    "DEFAULT_THROTTLE_RATES": {
        "coupon": os.getenv("THROTTLE_COUPON_RATE", "10/min"),
        "invoice": os.getenv("THROTTLE_INVOICE_RATE", "30/min"),
        "cart": os.getenv("THROTTLE_CART_RATE", "60/min"),
        "checkout_guest": os.getenv("THROTTLE_CHECKOUT_GUEST_RATE", "60/min"),
        "auth": os.getenv("THROTTLE_AUTH_RATE", "10/min"),
        "register": os.getenv("THROTTLE_REGISTER_RATE", "5/min"),
        "username-probe": os.getenv("THROTTLE_USERNAME_PROBE_RATE", "5/min"),
        "recovery": os.getenv("THROTTLE_RECOVERY_RATE", "5/min"),
        "guest_recovery": os.getenv("THROTTLE_GUEST_RECOVERY_RATE", "5/min"),
        "guest_claim": os.getenv("THROTTLE_GUEST_CLAIM_RATE", "10/min"),
        "payment": os.getenv("PAYMENT_THROTTLE_RATE", "10/min"),
        "guest_payment": os.getenv("THROTTLE_GUEST_PAYMENT_RATE", "10/min"),
        "guest_verify": os.getenv("THROTTLE_GUEST_VERIFY_RATE", "10/min"),
        "restock": os.getenv("THROTTLE_RESTOCK_RATE", "5/min"),
        "restock-guest": os.getenv("THROTTLE_RESTOCK_GUEST_RATE", "5/min"),
        "restock-unsubscribe": os.getenv("THROTTLE_RESTOCK_UNSUBSCRIBE_RATE", "10/min"),
        "webhook": os.getenv("THROTTLE_WEBHOOK_RATE", "120/min"),
        "tracking": os.getenv("THROTTLE_TRACKING_RATE", "60/min"),
    },
    "NUM_PROXIES": max(0, _env_int("NUM_PROXIES", 0)),
}


def _version_from(*candidates):
    """The first VERSION file that exists; none is a packaging error."""
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8").strip()
    raise RuntimeError(
        "No VERSION stamp found (looked for: "
        + ", ".join(str(candidate) for candidate in candidates)
        + "); refusing to invent a schema version."
    )


def _repo_version():
    """Repo-root VERSION in a checkout, backend/VERSION in the Docker image."""
    return _version_from(BASE_DIR.parent / "VERSION", BASE_DIR / "VERSION")


# Staff only: the schema lists the admin and webhook surface. The browser UIs
# authenticate with the admin session, so SessionAuthentication is listed too.
SPECTACULAR_SETTINGS = {
    "TITLE": "Cartwright API",
    "DESCRIPTION": (
        "Cartwright headless commerce core -- storefront, accounts, admin "
        "operations and the payment/carrier webhooks, under /api/v1/. "
        "Money travels as decimal JSON values (minor units exist only at "
        "the payment gateway). Every error response uses one envelope: "
        "{error, code, details}."
    ),
    "VERSION": _repo_version(),
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAdminUser"],
    "SERVE_AUTHENTICATION": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "PREPROCESSING_HOOKS": ["config.openapi.only_v1_endpoints"],
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "config.openapi.type_blank_string_alternatives",
    ],
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
    "REDOC_UI_SETTINGS": {"disableSearch": True},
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

# Raise on a non-envelope error body instead of rewriting it.
ERROR_ENVELOPE_STRICT = _env_bool("ERROR_ENVELOPE_STRICT", False)
