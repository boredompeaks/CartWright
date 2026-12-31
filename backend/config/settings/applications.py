"""Installed apps, middleware, templates and entry points."""

from .env import BASE_DIR

INSTALLED_APPS = [
    # Swaps the default admin site for one whose login form requires a TOTP code
    # from privileged staff.
    "config.apps.MFAAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Registers the pg_trgm similarity lookups catalogue search uses on PG.
    "django.contrib.postgres",
    "rest_framework",
    # The OpenAPI generator (S10) and its bundled UI assets: [sidecar] ships
    # the Swagger UI / Redoc files so no CDN dist is ever fetched (SECURE_CSP
    # below is self-only).
    "drf_spectacular",
    "drf_spectacular_sidecar",
    # Token tables behind refresh rotation, logout and session invalidation.
    "rest_framework_simplejwt.token_blacklist",
    "products",
    "cart",
    "orders",
    "accounts",
    # Shipping methods/rates and the server-side pricing both estimate and
    # checkout read.
    "shipping",
    # The policy-driven tax engine and its owner-maintained rate table.
    "tax",
    "ops",
    "backoffice",
    "common",
    "corsheaders",
]

MIDDLEWARE = [
    # First so X-Request-ID is on every response, including ones produced above
    # the view and the unhandled-exception 500.
    "common.middleware.RequestIDMiddleware",
    # Above admission, so shed requests are counted too.
    "common.metrics_http.MetricsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Above WhiteNoise, or static short-circuits would escape the policy. The
    # nonce reaches admin templates through the csp context processor below.
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    # Serves STATIC_ROOT from the app process so DEBUG=false still returns admin
    # assets; its documented slot is below SecurityMiddleware.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "common.middleware.ResilientSessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    # Bounded per-process admission (backpressure slice 2): sheds excess with
    # 503 + Retry-After before auth/DB work. After CORS so shed responses keep
    # their CORS headers; before the CSRF/auth stack so shedding is cheap.
    "common.admission.AdmissionControlMiddleware",
    "django.middleware.common.CommonMiddleware",
    "accounts.api_key_auth.RefuseStrayApiKeyMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "accounts.sessions.factor_session_middleware",
    # Staff preferences (timezone/language/theme) for /admin/, resolved from
    # the user's row and always deactivated before the next request.
    "backoffice.middleware.StaffPreferenceMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Rewrites ad-hoc {"error": ...} returns into the uniform envelope (or raises
    # under ERROR_ENVELOPE_STRICT, #71); DRF exceptions are enveloped at the
    # source, so each response is wrapped once.
    "common.errors.ErrorEnvelopeMiddleware",
    # Innermost so it sees every view's database error: tightens the thread's
    # Postgres session timeouts by path class and answers a timeout as
    # 503/409 + Retry-After instead of a 500 (backpressure slice 1).
    "common.middleware.DatabaseTimeoutMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                # Puts the request's CSP nonce in template context so admin
                # script/style tags render the same nonce the middleware sends.
                "django.template.context_processors.csp",
                "backoffice.context_processors.backoffice_theme",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
