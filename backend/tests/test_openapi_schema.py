"""S10: the staff-only, v1-only OpenAPI contract (config/urls.py schema routes).

Hand-written oracles, derived from the URL tree and the owner-approved
defaults (D7) -- not from captured generator output:

* access: the schema enumerates admin + webhook surface, so anonymous
  callers are challenged (401 -- JWT is the first authentication class, so
  it supplies the Bearer challenge) and authenticated non-staff callers
  are refused (403); staff (``is_staff``) get 200 on the schema and UIs,
  by admin session cookie (the browser path: ``SERVE_AUTHENTICATION``
  recognises the Django session, which the DRF default chain's CSRF-gate
  session class never authenticates) and by API JWT alike. Access tests
  log in for real -- ``force_authenticate`` would skip both authenticators
  and prove nothing about either path.
* CSP: SECURE_CSP is self+nonce, so both UIs' inline initializer (and
  inline style) must carry this response's nonce -- asserted against the
  nonce in the response's own CSP header, or Swagger/Redoc render blank.
* info: title is "Cartwright API"; version is the repo-root VERSION file.
* paths: v1-only (every path under /api/v1/) with a count floor plus
  sentinel routes read off config/urls.py's four v1 families.
* components: a bearer security scheme exists, and the shared
  ErrorEnvelope matches common/errors.py's wire shape exactly
  (``{error: str, code: str, details: dict}``, all three required).

The hook unit test is the non-vacuity control for the v1 filter: fed a
synthetic legacy+v1 endpoint list, it must keep only the v1 entries, so a
filter that kept everything (or nothing) fails here rather than hiding
inside the generated document.
"""

import re
from html.parser import HTMLParser
from pathlib import Path

from django.conf import settings

from common.testing import ApiTestCase
from config.openapi import only_v1_endpoints

REPO_ROOT = Path(__file__).resolve().parents[2]

SCHEMA_URL = "/api/v1/schema/"
SWAGGER_URL = "/api/v1/schema/swagger-ui/"
REDOC_URL = "/api/v1/schema/redoc/"

# Sentinel routes, one per v1 family in config/urls.py, plus the schema
# route itself. Each must survive generation; the floor guards the rest.
SENTINEL_PATHS = {
    "/api/v1/store/products/",
    "/api/v1/store/orders/checkout/",
    "/api/v1/account/login/",
    "/api/v1/admin/orders/",
    "/api/v1/webhooks/razorpay/",
    "/api/v1/schema/",
}
PATH_FLOOR = 50
# The ApiTestCase factory password (common/testing.py defaults).
TEST_PASSWORD = "S3cure-Passphrase!"


class _InlineTagCollector(HTMLParser):
    """Attrs of every inline <script>/<style> in a UI page (src-less scripts).

    HTMLParser, not a regexp: tag/attribute case is normalised by the
    parser, so the check cannot drift from what a browser accepts.
    """

    def __init__(self):
        super().__init__()
        self.inline_scripts = []
        self.inline_styles = []

    def handle_starttag(self, tag, attrs):
        parsed = dict(attrs)
        if tag == "script" and "src" not in parsed:
            self.inline_scripts.append(parsed)
        elif tag == "style":
            self.inline_styles.append(parsed)


class OpenApiAccessTests(ApiTestCase):
    def setUp(self):
        self.staff = self.make_staff("openapi-staff")
        self.buyer = self.make_user("openapi-buyer")

    def test_anonymous_is_challenged_on_schema_and_both_uis(self):
        client = self.fresh_client()
        for url in (SCHEMA_URL, SWAGGER_URL, REDOC_URL):
            with self.subTest(url=url):
                res = client.get(url)
                self.assertEqual(res.status_code, 401, res.content[:200])

    def test_authenticated_non_staff_session_is_forbidden_on_schema_and_uis(self):
        client = self.fresh_client()
        self.assertTrue(client.login(username="openapi-buyer", password=TEST_PASSWORD))
        for url in (SCHEMA_URL, SWAGGER_URL, REDOC_URL):
            with self.subTest(url=url):
                res = client.get(url)
                self.assertEqual(res.status_code, 403, res.content[:200])

    def test_staff_session_gets_the_schema(self):
        client = self.fresh_client()
        self.assertTrue(client.login(username="openapi-staff", password=TEST_PASSWORD))
        res = client.get(SCHEMA_URL, HTTP_ACCEPT="application/json")
        self.assertEqual(res.status_code, 200, res.content[:200])
        self.assertIn("application/json", res["Content-Type"])

    def test_staff_jwt_gets_the_schema(self):
        client = self.fresh_client()
        _res, token = self.api_login("openapi-staff", client=client)
        self.assertIsNotNone(token, "staff JWT login failed")
        res = client.get(SCHEMA_URL, HTTP_ACCEPT="application/json")
        self.assertEqual(res.status_code, 200, res.content[:200])

    def test_staff_session_gets_both_uis_pointing_at_the_schema(self):
        client = self.fresh_client()
        self.assertTrue(client.login(username="openapi-staff", password=TEST_PASSWORD))
        for url in (SWAGGER_URL, REDOC_URL):
            with self.subTest(url=url):
                res = client.get(url)
                self.assertEqual(res.status_code, 200, res.content[:200])
                self.assertIn(b"/api/v1/schema/", res.content)

    def test_both_uis_inline_script_and_style_carry_the_response_nonce(self):
        client = self.fresh_client()
        self.assertTrue(client.login(username="openapi-staff", password=TEST_PASSWORD))
        for url in (SWAGGER_URL, REDOC_URL):
            with self.subTest(url=url):
                res = client.get(url)
                self.assertEqual(res.status_code, 200, res.content[:200])
                csp = res.headers["Content-Security-Policy"]
                match = re.search(r"'nonce-([^']+)'", csp)
                self.assertIsNotNone(match, csp)
                response_nonce = match.group(1)
                collector = _InlineTagCollector()
                collector.feed(res.content.decode())
                self.assertTrue(collector.inline_scripts, "no inline script to nonce")
                self.assertTrue(collector.inline_styles, "no inline style to nonce")
                for attrs in collector.inline_scripts + collector.inline_styles:
                    self.assertEqual(attrs.get("nonce"), response_nonce, attrs)
        # Redoc creates its stylesheet at runtime (styled-components), so
        # the template must hand the script's own nonce to Redoc.init --
        # a nonced page shell alone leaves the renderer blocked.
        client = self.fresh_client()
        self.assertTrue(client.login(username="openapi-staff", password=TEST_PASSWORD))
        res = client.get(REDOC_URL)
        self.assertEqual(res.status_code, 200, res.content[:200])
        self.assertIn(b"Redoc.init(", res.content)
        self.assertIn(b"document.currentScript.nonce", res.content)
        # Search is deliberately disabled (its blob: worker is CSP-blocked);
        # the served settings must carry it, not a silently broken control.
        self.assertEqual(
            settings.SPECTACULAR_SETTINGS["REDOC_UI_SETTINGS"],
            {"disableSearch": True},
        )
        self.assertIn(b"disableSearch", res.content)


class OpenApiContentTests(ApiTestCase):
    _schema_cache = None

    def setUp(self):
        self.staff = self.make_staff("openapi-staff")
        self.assertTrue(
            self.client.login(username="openapi-staff", password=TEST_PASSWORD)
        )

    def _schema(self):
        if type(self)._schema_cache is None:
            res = self.client.get(SCHEMA_URL, HTTP_ACCEPT="application/json")
            self.assertEqual(res.status_code, 200, res.content[:200])
            type(self)._schema_cache = res.json()
        return type(self)._schema_cache

    def test_info_title_description_and_repo_version(self):
        info = self._schema()["info"]
        self.assertEqual(info["title"], "Cartwright API")
        self.assertIn("/api/v1/", info["description"])
        repo_version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(info["version"], repo_version)
        self.assertEqual(settings.SPECTACULAR_SETTINGS["VERSION"], repo_version)
        self.assertEqual(settings.SPECTACULAR_SETTINGS["TITLE"], "Cartwright API")

    def test_paths_are_v1_only_with_floor_and_sentinels(self):
        paths = set(self._schema()["paths"])
        self.assertGreaterEqual(
            len(paths), PATH_FLOOR, f"only {len(paths)} paths generated"
        )
        self.assertTrue(
            all(path.startswith("/api/v1/") for path in paths),
            [path for path in paths if not path.startswith("/api/v1/")],
        )
        self.assertLessEqual(SENTINEL_PATHS, paths)

    def test_a_bearer_security_scheme_is_present(self):
        schemes = self._schema()["components"]["securitySchemes"]
        self.assertTrue(schemes, "no security schemes generated")
        self.assertTrue(
            any(
                scheme.get("type") == "http"
                and str(scheme.get("scheme", "")).lower() == "bearer"
                for scheme in schemes.values()
            ),
            f"no bearer scheme in {schemes!r}",
        )

    def test_the_error_envelope_component_matches_the_wire_shape(self):
        envelope = self._schema()["components"]["schemas"]["ErrorEnvelope"]
        self.assertEqual(set(envelope["required"]), {"error", "code", "details"})
        properties = envelope["properties"]
        self.assertEqual(set(properties), {"error", "code", "details"})
        self.assertEqual(properties["error"]["type"], "string")
        self.assertEqual(properties["code"]["type"], "string")
        self.assertEqual(properties["details"]["type"], "object")


class OnlyV1EndpointsHookTests(ApiTestCase):
    def test_keeps_only_v1_endpoints_from_a_mixed_list(self):
        endpoints = [
            ("/api/products/", None, "GET", None),
            ("/api/v1/store/products/", None, "GET", None),
            ("/api/orders/", None, "POST", None),
            ("/api/v1/store/orders/checkout/", None, "POST", None),
            ("/api/v1/schema/", None, "GET", None),
            ("/health/", None, "GET", None),
        ]
        kept = [path for path, _regex, _method, _cb in only_v1_endpoints(endpoints)]
        self.assertEqual(
            kept,
            [
                "/api/v1/store/products/",
                "/api/v1/store/orders/checkout/",
                "/api/v1/schema/",
            ],
        )
