"""S10/S11: the staff-only, v1-only OpenAPI contract and its committed file.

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
* sidecar surface: the UIs serve the pinned local sidecar assets only --
  SIDECAR dist settings, the sidecar app installed, every asset URL in
  the served pages under /static/drf_spectacular_sidecar/, no CDN host.
* version stamp: backend/VERSION (baked into the Docker image) equals the
  repo-root VERSION, and `_version_from` raises when no stamp exists
  instead of inventing a version.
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

S11 adds the committed ``backend/docs/openapi.yaml``: it must parse, carry
the same literal info/paths/security oracles as the live schema, and be
byte-identical to a fresh generator run (the CI drift gate's comparison,
mirrored in-process via a subprocess with ``PYTHONHASHSEED=0``). A tampered
copy -- still valid YAML -- must fail that same byte comparison, so the
gate cannot pass on a merely parseable file.

S12 annotates the function-based/APIView views the generator could not
describe (money/admin/webhook first, then the rest) and attaches the
committed schema to every GitHub Release. The S12 tests below pin the
annotated wire contracts read off those views -- required request fields,
signature headers, Idempotency-Key, ErrorEnvelope error refs, and the
bare-body exceptions (204 deletes, carrier-webhook status codes, and the
cart-item DELETE that really returns the cart) -- so an annotation that
drifts from its view fails here, not in a generated client. They also pin
that annotation changed no endpoint: same 60 paths / 75 operations the
S11 file carried when annotated (the admin bulk price/stock endpoints added
later raise the exact pin to 62 paths / 77 operations).
"""

import difflib
import os
import re
import subprocess
import sys
import tempfile
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock, skipUnless

import yaml
from django.conf import settings
from django.db import connection
from django.test import RequestFactory, SimpleTestCase
from drf_spectacular.generators import SchemaGenerator
from jsonschema import Draft202012Validator

import config.settings as config_settings
from accounts.api_key_auth import PUBLIC, KeyScopePermission
from accounts.api_keys import PREFIX_LENGTH
from common.testing import ApiTestCase
from config.openapi import only_v1_endpoints, type_blank_string_alternatives
from config.schema_views import CachedSchemaAPIView

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = Path(__file__).resolve().parents[1]
COMMITTED_OPENAPI = BACKEND_DIR / "docs" / "openapi.yaml"
HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
# Measured at S11: the committed file carries 75 operations. A floor, not an
# exact count, so legitimate additions never red this -- shrinkage does.
OPERATION_FLOOR = 75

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
        self.asset_urls = []

    def handle_starttag(self, tag, attrs):
        parsed = dict(attrs)
        if tag == "script" and "src" not in parsed:
            self.inline_scripts.append(parsed)
        elif tag == "style":
            self.inline_styles.append(parsed)
        for key in ("src", "href"):
            if parsed.get(key):
                self.asset_urls.append(parsed[key])


class _SchemaCacheIsolatedTestCase(ApiTestCase):
    """Reset the process-wide schema cache around every test.

    ``CachedSchemaAPIView._schema_cache`` outlives the per-test database
    rollback, and sqlite reuses rolled-back primary keys, so a later test's
    user fingerprint can collide with an earlier test's entry and be served
    a cached document (observed as 0 generations where 1 is expected).
    Clearing on both sides keeps every test order isolated on either
    backend.
    """

    def _pre_setup(self):
        super()._pre_setup()
        CachedSchemaAPIView._schema_cache.clear()

    def _post_teardown(self):
        try:
            CachedSchemaAPIView._schema_cache.clear()
        finally:
            super()._post_teardown()


class OpenApiAccessTests(_SchemaCacheIsolatedTestCase):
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

    def test_authenticated_non_staff_jwt_is_forbidden_on_schema_and_uis(self):
        client = self.fresh_client()
        _res, token = self.api_login("openapi-buyer", client=client)
        self.assertIsNotNone(token, "non-staff JWT login failed")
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
                self.assertNotIn("Content-Security-Policy-Report-Only", res.headers)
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


class OpenApiAuthErrorTests(_SchemaCacheIsolatedTestCase):
    """L1: an auth failure is answered as 401/403 for every Accept header.

    The UIs are HTML-only, so DRF's content negotiation runs before
    authentication; an ``Accept`` it cannot satisfy used to reach template
    rendering with an unresolved ``request.user``, and re-running the failed
    authenticator there turned the intended 401 into a 500.
    """

    def test_invalid_bearer_with_any_accept_is_401_not_500_on_both_uis(self):
        client = self.fresh_client()
        for url in (SWAGGER_URL, REDOC_URL):
            for accept in (
                "application/json",
                "*/*",
                "text/html",
                "application/xml",
            ):
                with self.subTest(url=url, accept=accept):
                    res = client.get(
                        url,
                        HTTP_AUTHORIZATION="Bearer not-a-jwt",
                        HTTP_ACCEPT=accept,
                    )
                    self.assertEqual(res.status_code, 401, res.content[:300])

    def test_html_auth_failure_links_to_login_without_reflecting_raw_query(self):
        client = self.fresh_client()
        res = client.get(
            SWAGGER_URL + '?next="><script>alert(1)</script>',
            HTTP_AUTHORIZATION="Bearer not-a-jwt",
            HTTP_ACCEPT="text/html",
        )
        self.assertEqual(res.status_code, 401, res.content[:300])
        self.assertIn(b"/admin/login/?next=", res.content)
        self.assertNotIn(b"<script>", res.content)

    def test_json_accept_auth_failure_carries_the_json_envelope_and_challenge(self):
        client = self.fresh_client()
        for url in (SWAGGER_URL, REDOC_URL):
            with self.subTest(url=url):
                res = client.get(
                    url,
                    HTTP_AUTHORIZATION="Bearer not-a-jwt",
                    HTTP_ACCEPT="application/json",
                )
                self.assertEqual(res.status_code, 401, res.content[:300])
                self.assertIn("application/json", res["Content-Type"])
                body = res.json()
                self.assertEqual(body["code"], "not_authenticated")
                self.assertTrue(body["error"])
                self.assertIsInstance(body["details"], dict)
                self.assertTrue(
                    res["WWW-Authenticate"].startswith("Bearer"),
                    res["WWW-Authenticate"],
                )


class OpenApiSchemaCacheTests(_SchemaCacheIsolatedTestCase):
    """A2: repeated schema loads reuse one generated document per process."""

    def setUp(self):
        self.staff = self.make_staff("cache-staff")
        self.assertTrue(
            self.client.login(username="cache-staff", password=TEST_PASSWORD)
        )

    def _count_generator_calls(self, requests, url=SCHEMA_URL):
        real = SchemaGenerator.get_schema
        calls = []

        def counting(generator, *args, **kwargs):
            calls.append(1)
            return real(generator, *args, **kwargs)

        responses = []
        with mock.patch.object(SchemaGenerator, "get_schema", counting):
            for _ in range(requests):
                responses.append(self.client.get(url, HTTP_ACCEPT="application/json"))
        return calls, responses

    def test_second_schema_request_does_not_regenerate(self):
        calls, responses = self._count_generator_calls(2)
        first, second = responses
        for response in responses:
            self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(len(calls), 1, "the second request regenerated the schema")
        self.assertEqual(first.content, second.content)

    def test_cached_bytes_match_a_fresh_generation(self):
        cached = self.client.get(SCHEMA_URL, HTTP_ACCEPT="application/json")
        self.assertEqual(cached.status_code, 200, cached.content[:300])

        class _NeverStores(dict):
            def __setitem__(self, key, value):
                pass

        with mock.patch.object(CachedSchemaAPIView, "_schema_cache", _NeverStores()):
            fresh = self.client.get(SCHEMA_URL, HTTP_ACCEPT="application/json")
        self.assertEqual(fresh.status_code, 200, fresh.content[:300])
        self.assertEqual(cached.content, fresh.content)

    def test_permission_change_is_not_served_from_the_cache(self):
        calls, _responses = self._count_generator_calls(1)
        self.assertEqual(len(calls), 1)
        # The generator filters operations through each view's permission
        # classes, so a cache key that ignored the user's roles could leak
        # one role's document to another.
        self.staff.groups.clear()
        calls, _responses = self._count_generator_calls(1)
        self.assertEqual(len(calls), 1, "stale document served after a role change")

    def test_version_and_lang_each_get_a_distinct_cache_entry(self):
        # ?version= and ?lang= are client-mintable variants: the first
        # request for a variant must miss the plain entry and a repeat must
        # hit the variant's own entry, or one variant's document could be
        # served for another.
        for query in ("?version=2", "?lang=fr"):
            with self.subTest(query=query):
                CachedSchemaAPIView._schema_cache.clear()
                calls, _responses = self._count_generator_calls(1)
                self.assertEqual(len(calls), 1)
                for attempt, expected in ((1, 1), (2, 0)):
                    calls, responses = self._count_generator_calls(
                        1, SCHEMA_URL + query
                    )
                    self.assertEqual(
                        len(calls),
                        expected,
                        f"{query} attempt {attempt} generated {len(calls)} docs",
                    )
                    self.assertEqual(responses[0].status_code, 200)

    def test_version_and_lang_are_read_into_the_cache_key(self):
        # The request-level test above cannot see the raw ?lang= component:
        # the generator activates it via translation.override, so the
        # effective language alone would already split the entries. Pin the
        # key itself so deleting either component is caught.
        view = CachedSchemaAPIView()
        factory = RequestFactory()
        plain_key = view._schema_cache_key(factory.get(SCHEMA_URL), "")
        for query in ("?version=2", "?lang=fr"):
            with self.subTest(query=query):
                request = factory.get(SCHEMA_URL + query)
                version = view._get_version_parameter(request) or ""
                self.assertNotEqual(
                    view._schema_cache_key(request, version),
                    plain_key,
                    f"{query} is not part of the cache key",
                )


class OpenApiContentTests(_SchemaCacheIsolatedTestCase):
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


class OpenApiSidecarSurfaceTests(_SchemaCacheIsolatedTestCase):
    """The UI assets are pinned local files, never a floating CDN dist."""

    def setUp(self):
        self.staff = self.make_staff("openapi-staff")
        self.assertTrue(
            self.client.login(username="openapi-staff", password=TEST_PASSWORD)
        )

    def test_sidecar_settings_and_app_are_pinned(self):
        self.assertIn("drf_spectacular_sidecar", settings.INSTALLED_APPS)
        self.assertEqual(settings.SPECTACULAR_SETTINGS["SWAGGER_UI_DIST"], "SIDECAR")
        self.assertEqual(
            settings.SPECTACULAR_SETTINGS["SWAGGER_UI_FAVICON_HREF"], "SIDECAR"
        )
        self.assertEqual(settings.SPECTACULAR_SETTINGS["REDOC_DIST"], "SIDECAR")

    def test_ui_asset_urls_are_local_sidecar_paths_with_no_cdn_host(self):
        for url in (SWAGGER_URL, REDOC_URL):
            with self.subTest(url=url):
                res = self.client.get(url)
                self.assertEqual(res.status_code, 200, res.content[:200])
                for cdn_host in (
                    b"jsdelivr",
                    b"unpkg",
                    b"cdn.",
                    b"http://",
                    b"https://",
                ):
                    self.assertNotIn(cdn_host, res.content)
                collector = _InlineTagCollector()
                collector.feed(res.content.decode())
                self.assertTrue(collector.asset_urls, "no assets collected")
                for asset_url in collector.asset_urls:
                    self.assertTrue(
                        asset_url.startswith("/static/drf_spectacular_sidecar/"),
                        asset_url,
                    )


class RepoVersionStampTests(SimpleTestCase):
    def test_backend_stamp_matches_the_repo_version(self):
        repo_version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        stamp = (
            (Path(__file__).resolve().parents[1] / "VERSION")
            .read_text(encoding="utf-8")
            .strip()
        )
        self.assertEqual(stamp, repo_version)
        self.assertEqual(settings.SPECTACULAR_SETTINGS["VERSION"], repo_version)

    def test_version_from_prefers_the_first_stamp_and_raises_when_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            first = directory / "VERSION"
            second = directory / "image" / "VERSION"
            second.parent.mkdir()
            first.write_text("1.2.3\n", encoding="utf-8")
            second.write_text("4.5.6\n", encoding="utf-8")
            self.assertEqual(config_settings._version_from(first, second), "1.2.3")
            first.unlink()
            self.assertEqual(config_settings._version_from(first, second), "4.5.6")
            second.unlink()
            with self.assertRaises(RuntimeError):
                config_settings._version_from(first, second)


class OnlyV1EndpointsHookTests(_SchemaCacheIsolatedTestCase):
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


class TypeBlankStringAlternativesHookTests(SimpleTestCase):
    def test_types_only_the_blank_alternative_and_keeps_it(self):
        result = {
            "components": {
                "schemas": {
                    "WithNull": {
                        "properties": {
                            "slug": {
                                "nullable": True,
                                "oneOf": [
                                    {"type": "string", "maxLength": 5},
                                    {"type": "string", "maxLength": 0},
                                ],
                            }
                        }
                    },
                    "WithTitle": {
                        "properties": {
                            "email": {
                                "title": "Email address",
                                "oneOf": [
                                    {
                                        "type": "string",
                                        "format": "email",
                                        "maxLength": 254,
                                    },
                                    {"type": "string", "maxLength": 0},
                                ],
                            }
                        }
                    },
                    "Untouched": {
                        "properties": {
                            "pair": {
                                "oneOf": [
                                    {"type": "string", "maxLength": 5},
                                    {"type": "string", "maxLength": 1},
                                ]
                            }
                        }
                    },
                }
            }
        }
        type_blank_string_alternatives(result, None, None, True)
        schemas = result["components"]["schemas"]
        self.assertEqual(
            schemas["WithNull"]["properties"]["slug"],
            {
                "nullable": True,
                "type": "string",
                "oneOf": [
                    {"type": "string", "maxLength": 5},
                    {"type": "string", "maxLength": 0},
                ],
            },
        )
        self.assertEqual(
            schemas["WithTitle"]["properties"]["email"],
            {
                "title": "Email address",
                "type": "string",
                "oneOf": [
                    {"type": "string", "format": "email", "maxLength": 254},
                    {"type": "string", "maxLength": 0},
                ],
            },
        )
        self.assertEqual(
            schemas["Untouched"]["properties"]["pair"],
            {
                "oneOf": [
                    {"type": "string", "maxLength": 5},
                    {"type": "string", "maxLength": 1},
                ]
            },
        )


class CommittedOpenApiFileTests(SimpleTestCase):
    """S11: backend/docs/openapi.yaml -- committed, parseable, drift-free."""

    # Literal operationIds for the sentinel paths, read off the generated
    # document at S11. A rename here means the generator's naming changed,
    # which a regenerated-client consumer would feel -- loud is correct.
    SENTINEL_OPERATION_IDS = {
        "/api/v1/store/products/": {
            "get": "store_products_retrieve",
            "post": "store_products_create",
        },
        "/api/v1/store/orders/checkout/": {"post": "store_orders_checkout_create"},
        "/api/v1/account/login/": {"post": "account_login_create"},
        "/api/v1/admin/orders/": {"get": "admin_orders_retrieve"},
        "/api/v1/webhooks/razorpay/": {"post": "webhooks_razorpay_create"},
        "/api/v1/schema/": {"get": "schema_retrieve"},
    }

    def _load_committed(self):
        self.assertTrue(
            COMMITTED_OPENAPI.is_file(),
            f"missing committed schema: {COMMITTED_OPENAPI}",
        )
        return yaml.safe_load(COMMITTED_OPENAPI.read_text(encoding="utf-8"))

    def _generate(self, directory):
        """Fresh generator output, byte-for-byte the CI drift gate's input."""
        target = Path(directory) / "openapi.yaml"
        env = {**os.environ, "PYTHONHASHSEED": "0"}
        proc = subprocess.run(
            [
                sys.executable,
                str(BACKEND_DIR / "manage.py"),
                "spectacular",
                "--color",
                "--validate",
                "--file",
                str(target),
            ],
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"spectacular failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}",
        )
        return target.read_bytes()

    def test_committed_file_parses_with_literal_info_v1_floor_and_sentinels(self):
        document = self._load_committed()
        self.assertEqual(document["openapi"], "3.0.3")
        self.assertEqual(document["info"]["title"], "Cartwright API")
        repo_version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(document["info"]["version"], repo_version)
        self.assertIn("/api/v1/", document["info"]["description"])

        paths = document["paths"]
        self.assertGreaterEqual(
            len(paths), PATH_FLOOR, f"only {len(paths)} committed paths"
        )
        self.assertTrue(
            all(path.startswith("/api/v1/") for path in paths),
            [path for path in paths if not path.startswith("/api/v1/")],
        )
        self.assertLessEqual(SENTINEL_PATHS, set(paths))
        for path, operations in self.SENTINEL_OPERATION_IDS.items():
            for method, operation_id in operations.items():
                self.assertEqual(
                    paths[path][method]["operationId"],
                    operation_id,
                    f"{method.upper()} {path}",
                )
        operation_count = sum(
            1
            for path_item in paths.values()
            for method in path_item
            if method.lower() in HTTP_METHODS
        )
        self.assertGreaterEqual(
            operation_count,
            OPERATION_FLOOR,
            f"only {operation_count} committed operations",
        )

    def test_no_description_names_a_legacy_api_path(self):
        """#79 PR4: every URL a view docstring puts in the contract is v1."""
        text = COMMITTED_OPENAPI.read_text(encoding="utf-8")
        legacy = re.findall(r"/api/(?!v1/)", text)
        self.assertEqual(legacy, [], "legacy /api/ paths still in openapi.yaml")

    def test_committed_file_carries_bearer_scheme_and_error_envelope(self):
        document = self._load_committed()
        schemes = document["components"]["securitySchemes"]
        self.assertEqual(
            schemes["jwtAuth"],
            {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
        )
        self.assertEqual(
            schemes["cookieAuth"],
            {"type": "apiKey", "in": "cookie", "name": "sessionid"},
        )
        envelope = document["components"]["schemas"]["ErrorEnvelope"]
        self.assertEqual(set(envelope["required"]), {"error", "code", "details"})
        self.assertEqual(set(envelope["properties"]), {"error", "code", "details"})
        self.assertEqual(envelope["properties"]["error"]["type"], "string")
        self.assertEqual(envelope["properties"]["code"]["type"], "string")
        self.assertEqual(envelope["properties"]["details"]["type"], "object")

    @skipUnless(connection.vendor == "postgresql", "integer bounds follow the engine")
    def test_committed_file_is_byte_identical_to_generator_output(self):
        committed = COMMITTED_OPENAPI.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            generated = self._generate(tmp)
        if generated != committed:
            diff = "\n".join(
                list(
                    difflib.unified_diff(
                        committed.decode("utf-8", errors="replace").splitlines(),
                        generated.decode("utf-8", errors="replace").splitlines(),
                        fromfile="docs/openapi.yaml (committed)",
                        tofile="docs/openapi.yaml (regenerated)",
                        lineterm="",
                    )
                )[:80]
            )
            self.fail(
                "committed docs/openapi.yaml has drifted from the generator; "
                "regenerate it with `python manage.py spectacular --color "
                f"--validate --file docs/openapi.yaml`.\nFirst diff lines:\n{diff}"
            )

    def test_tampered_copy_fails_the_same_byte_comparison(self):
        committed = COMMITTED_OPENAPI.read_bytes()
        tampered = committed.replace(
            b"title: Cartwright API", b"title: Cartwright API DRIFTED", 1
        )
        # The tamper must actually bite, and must stay parseable: the gate
        # under test is a byte diff, so a merely-invalid file would prove
        # nothing about drift detection.
        self.assertNotEqual(tampered, committed)
        self.assertEqual(
            yaml.safe_load(tampered.decode("utf-8"))["info"]["title"],
            "Cartwright API DRIFTED",
        )
        with tempfile.TemporaryDirectory() as tmp:
            generated = self._generate(tmp)
        self.assertNotEqual(
            tampered,
            generated,
            "a tampered schema passed the drift comparison",
        )
        diff_lines = list(
            difflib.unified_diff(
                generated.decode("utf-8", errors="replace").splitlines(),
                tampered.decode("utf-8", errors="replace").splitlines(),
                lineterm="",
            )
        )
        self.assertTrue(diff_lines, "unified diff of a tampered file was empty")
        self.assertTrue(
            any("Cartwright API DRIFTED" in line for line in diff_lines),
            diff_lines[:20],
        )

    def test_ci_workflow_carries_the_drift_gate(self):
        workflow = (
            REPO_ROOT / ".github" / "workflows" / "backend-tests.yml"
        ).read_text(encoding="utf-8")
        # Exact step lines, not bare words: "PYTHONHASHSEED" and
        # "--validate" also occur in this workflow's comments and error
        # echoes, so loose substrings would keep passing after the env pin
        # or the flag was deleted from the step that actually runs.
        self.assertIn(
            "- name: OpenAPI drift gate (committed docs/openapi.yaml)", workflow
        )
        self.assertIn('PYTHONHASHSEED: "0"', workflow)
        self.assertIn(
            'python manage.py spectacular --color --validate --file "${tmp}"',
            workflow,
        )
        self.assertIn('if ! diff -u docs/openapi.yaml "${tmp}"; then', workflow)


REF = "#/components/schemas/"
ERROR_REF = {"$ref": REF + "ErrorEnvelope"}


def _ref_schema(responses, code):
    return responses[str(code)]["content"]["application/json"]["schema"]


def _request_ref(operation):
    return operation["requestBody"]["content"]["application/json"]["schema"]


class S12AnnotationContractTests(SimpleTestCase):
    """S12: annotated wire contracts, hand-read off the views (not captured).

    Counts are the S11 file's exact shape (60 paths / 75 operations), raised
    to 62 paths / 77 operations by the two additive admin bulk endpoints, and
    to 64 / 79 by the order invoice and credit note downloads, and to
    65 / 80 by MFA recovery codes:
    annotation must enrich descriptions, never add/remove an endpoint.
    """

    def setUp(self):
        self.assertTrue(COMMITTED_OPENAPI.is_file())
        self.document = yaml.safe_load(COMMITTED_OPENAPI.read_text(encoding="utf-8"))
        self.paths = self.document["paths"]
        self.schemas = self.document["components"]["schemas"]

    def _op(self, path, method):
        return self.paths[path][method]

    def test_endpoint_set_is_at_67_paths_83_operations(self):
        self.assertEqual(len(self.paths), 67)
        operation_count = sum(
            1
            for path_item in self.paths.values()
            for method in path_item
            if method.lower() in HTTP_METHODS
        )
        self.assertEqual(operation_count, 83)

    def test_admin_bulk_price_and_stock_contracts(self):
        price = self._op("/api/v1/admin/products/bulk-price/", "post")
        self.assertEqual(_request_ref(price), {"$ref": REF + "BulkPriceRequest"})
        self.assertEqual(set(self.schemas["BulkPriceRequest"]["required"]), {"items"})
        self.assertEqual(
            self.schemas["BulkPriceRequest"]["properties"]["items"]["items"],
            {"$ref": REF + "BulkPriceItem"},
        )
        self.assertEqual(
            set(self.schemas["BulkPriceItem"]["required"]), {"product_id", "price"}
        )
        self.assertEqual(
            self.schemas["BulkPriceUpdated"]["properties"]["price"]["nullable"], True
        )
        self.assertEqual(
            _ref_schema(price["responses"], 200),
            {"$ref": REF + "BulkPriceResponse"},
        )
        for code in (400, 401, 403):
            self.assertEqual(_ref_schema(price["responses"], code), ERROR_REF, code)

        stock = self._op("/api/v1/admin/products/bulk-stock/", "post")
        self.assertEqual(_request_ref(stock), {"$ref": REF + "BulkStockRequest"})
        self.assertEqual(set(self.schemas["BulkStockRequest"]["required"]), {"items"})
        self.assertEqual(
            self.schemas["BulkStockRequest"]["properties"]["items"]["items"],
            {"$ref": REF + "BulkStockItem"},
        )
        self.assertEqual(
            set(self.schemas["BulkStockItem"]["required"]),
            {"product_id", "delta", "reason"},
        )
        self.assertEqual(
            self.schemas["BulkStockItem"]["properties"]["reason"],
            {"$ref": REF + "ReasonEnum"},
        )
        self.assertEqual(
            self.schemas["BulkStockItem"]["properties"]["note"]["maxLength"], 200
        )
        self.assertEqual(
            _ref_schema(stock["responses"], 201),
            {"$ref": REF + "BulkStockResponse"},
        )
        for code in (400, 401, 403):
            self.assertEqual(_ref_schema(stock["responses"], code), ERROR_REF, code)
        self.assertEqual(
            set(self.schemas["BulkStockAdjusted"]["required"]),
            {
                "product_id",
                "variant_id",
                "movement_id",
                "delta",
                "stock_after",
                "reason",
                "note",
            },
        )

    def test_only_legitimate_bare_responses_have_no_body(self):
        # Every other operation now describes its body. The exceptions are
        # real wire facts read off the views: DRF 204 deletes, and the
        # carrier webhooks answering bare status codes by design.
        bare = {
            (method, path, code)
            for path, path_item in self.paths.items()
            for method, operation in path_item.items()
            for code, response in operation.get("responses", {}).items()
            if response.get("description") == "No response body"
        }
        self.assertEqual(
            bare,
            {
                ("delete", "/api/v1/account/addresses/{id}/", "204"),
                ("delete", "/api/v1/account/wishlist/{id}/", "204"),
                ("delete", "/api/v1/store/products/{slug}/", "204"),
                ("post", "/api/v1/store/shipping/webhooks/delhivery/", "200"),
                ("post", "/api/v1/store/shipping/webhooks/delhivery/", "400"),
                ("post", "/api/v1/store/shipping/webhooks/delhivery/", "403"),
                ("post", "/api/v1/store/shipping/webhooks/delhivery/", "404"),
                ("post", "/api/v1/store/shipping/webhooks/shiprocket/", "200"),
                ("post", "/api/v1/store/shipping/webhooks/shiprocket/", "400"),
                ("post", "/api/v1/store/shipping/webhooks/shiprocket/", "403"),
                ("post", "/api/v1/store/shipping/webhooks/shiprocket/", "404"),
            },
        )

    def test_coverage_floors_request_bodies_and_error_envelope_refs(self):
        operations = [
            operation
            for path_item in self.paths.values()
            for operation in path_item.values()
        ]
        with_body = [op for op in operations if "requestBody" in op]
        self.assertGreaterEqual(len(with_body), 40)

        def _has_envelope_ref(operation):
            return any(
                media.get("schema") == ERROR_REF
                for response in operation["responses"].values()
                for media in response.get("content", {}).values()
            )

        with_envelope = [op for op in operations if _has_envelope_ref(op)]
        self.assertGreaterEqual(len(with_envelope), 50)

    def test_admin_refund_requires_reason_and_idempotency_key(self):
        op = self._op("/api/v1/admin/orders/{order_id}/refund/", "post")
        self.assertEqual(_request_ref(op), {"$ref": REF + "AdminRefundRequest"})
        request = self.schemas["AdminRefundRequest"]
        self.assertEqual(set(request["required"]), {"reason"})
        self.assertTrue(request["properties"]["amount"]["nullable"])
        header = {p["name"]: p for p in op["parameters"]}
        self.assertEqual(header["Idempotency-Key"]["in"], "header")
        self.assertTrue(header["Idempotency-Key"]["required"])
        self.assertEqual(
            _ref_schema(op["responses"], 201), {"$ref": REF + "AdminRefundReceipt"}
        )
        self.assertEqual(
            _ref_schema(op["responses"], 200), {"$ref": REF + "AdminRefundReceipt"}
        )
        for code in (400, 404, 409, 502):
            self.assertEqual(_ref_schema(op["responses"], code), ERROR_REF, code)
        self.assertEqual(op["security"], [{"jwtAuth": []}, {"apiKeyAuth": []}])

    def test_payment_verify_requires_the_gateway_triple(self):
        op = self._op("/api/v1/store/orders/payment/verify/", "post")
        self.assertEqual(_request_ref(op), {"$ref": REF + "VerifyPaymentRequest"})
        request = self.schemas["VerifyPaymentRequest"]
        self.assertEqual(
            set(request["required"]),
            {
                "order_id",
                "razorpay_order_id",
                "razorpay_payment_id",
                "razorpay_signature",
            },
        )
        self.assertEqual(
            _ref_schema(op["responses"], 200),
            {"$ref": REF + "VerifyPaymentResponse"},
        )
        for code in (400, 404, 409, 503):
            self.assertEqual(_ref_schema(op["responses"], code), ERROR_REF, code)

    def test_create_payment_amount_is_minor_units_int(self):
        response = self.schemas["CreatePaymentResponse"]
        self.assertEqual(response["properties"]["amount"]["type"], "integer")
        self.assertEqual(response["properties"]["amount_in_rupees"]["type"], "string")

    def test_refund_receipt_money_is_published_as_numbers(self):
        receipt = self.schemas["AdminRefundReceipt"]["properties"]
        row = self.schemas["AdminRefundRow"]["properties"]
        for field in (
            receipt["refunded_total"],
            receipt["refundable_remaining"],
            row["amount"],
        ):
            self.assertEqual(field["type"], "number")

    def test_checkout_requires_the_six_shipping_fields(self):
        op = self._op("/api/v1/store/orders/checkout/", "post")
        self.assertEqual(_request_ref(op), {"$ref": REF + "CheckoutRequest"})
        request = self.schemas["CheckoutRequest"]
        self.assertEqual(
            set(request["required"]),
            {"full_name", "phone", "address", "city", "state", "pincode"},
        )
        enum = self.schemas["CheckoutRequestPaymentMethodEnum"]
        self.assertEqual(enum["enum"], ["prepaid", "cod"])
        header = {p["name"]: p for p in op["parameters"]}
        self.assertTrue(header["Idempotency-Key"]["required"])
        self.assertEqual(_ref_schema(op["responses"], 201), {"$ref": REF + "Order"})

    def test_razorpay_webhook_is_signature_documented_not_jwt_secured(self):
        op = self._op("/api/v1/webhooks/razorpay/", "post")
        self.assertNotIn("security", op)
        params = {p["name"]: p for p in op["parameters"]}
        for name in ("X-Razorpay-Signature", "X-Razorpay-Event-Id"):
            self.assertEqual(params[name]["in"], "header", name)
            self.assertTrue(params[name]["required"], name)
        self.assertEqual(_request_ref(op), {"$ref": REF + "RazorpayWebhookRequest"})
        for code in (400, 503):
            self.assertEqual(_ref_schema(op["responses"], code), ERROR_REF, code)

    def test_carrier_webhooks_document_token_header_and_bare_codes(self):
        for path, header in (
            ("/api/v1/store/shipping/webhooks/shiprocket/", "x-api-key"),
            ("/api/v1/store/shipping/webhooks/delhivery/", "x-delhivery-token"),
        ):
            with self.subTest(path=path):
                op = self._op(path, "post")
                self.assertNotIn("security", op)
                params = {p["name"]: p for p in op["parameters"]}
                self.assertEqual(params[header]["in"], "header")
                self.assertTrue(params[header]["required"])
                for code in ("200", "400", "403", "404"):
                    self.assertEqual(
                        op["responses"][code]["description"],
                        "No response body",
                        code,
                    )

    def test_shipping_estimate_requires_state_and_pincode(self):
        op = self._op("/api/v1/store/shipping/estimate/", "get")
        params = {p["name"]: p for p in op["parameters"] if p["in"] == "query"}
        self.assertEqual(set(params), {"state", "pincode", "cod", "shipping_method"})
        required = {name for name, p in params.items() if p.get("required")}
        self.assertEqual(required, {"state", "pincode"})
        self.assertEqual(_ref_schema(op["responses"], 400), ERROR_REF)

    def test_inventory_adjust_reason_vocabulary_and_int_delta(self):
        op = self._op("/api/v1/admin/inventory/adjustments/", "post")
        self.assertEqual(_request_ref(op), {"$ref": REF + "InventoryAdjustRequest"})
        request = self.schemas["InventoryAdjustRequest"]
        self.assertEqual(set(request["required"]), {"product_id", "delta", "reason"})
        self.assertEqual(
            self.schemas["ReasonEnum"]["enum"],
            ["sale", "restock", "correction", "damage", "returned", "other"],
        )
        self.assertEqual(
            _ref_schema(op["responses"], 201),
            {"$ref": REF + "InventoryAdjustResponse"},
        )

    def test_cart_item_delete_returns_the_cart_not_204(self):
        # Read off cart.views.cart_item_detail: DELETE answers 200 + cart.
        op = self._op("/api/v1/store/cart/{item_id}/", "delete")
        self.assertEqual(_ref_schema(op["responses"], 200), {"$ref": REF + "Cart"})
        self.assertNotIn("204", op["responses"])

    def test_product_serializer_field_types_are_not_all_strings(self):
        product = self.schemas["Product"]
        self.assertEqual(product["properties"]["price"]["type"], "string")
        self.assertTrue(product["properties"]["price"]["nullable"])
        self.assertEqual(product["properties"]["stock"]["type"], "integer")
        self.assertEqual(product["properties"]["in_stock"]["type"], "boolean")
        self.assertEqual(product["properties"]["variant_count"]["type"], "integer")
        self.assertEqual(
            product["properties"]["variants"]["items"],
            {"$ref": REF + "_ProductVariant"},
        )

    def test_guest_order_detail_token_header_is_the_credential(self):
        op = self._op("/api/v1/store/orders/guest/{order_number}/", "get")
        self.assertNotIn("security", op)
        params = {p["name"]: p for p in op["parameters"]}
        self.assertEqual(params["X-Guest-Order-Token"]["in"], "header")
        self.assertTrue(params["X-Guest-Order-Token"]["required"])
        self.assertEqual(_ref_schema(op["responses"], 200), {"$ref": REF + "Order"})


class S12UndefinedStateTests(SimpleTestCase):
    """S12(d): lifecycle fields carry their real vocabulary, not bare strings.

    Read off the committed document: every order/payment/fulfilment/refund/
    return/shipment lifecycle value is a reference to a named enum (or a
    ChoiceField-minted component), and the two knowable payload maps publish
    their keys instead of ``additionalProperties: {}``.
    """

    LIFECYCLE_ENUMS = {
        "OrderStatusEnum": [
            "pending",
            "confirmed",
            "shipped",
            "delivered",
            "cancelled",
        ],
        "PaymentStatusEnum": [
            "pending",
            "captured",
            "failed",
            "partially_refunded",
            "refunded",
            "cod_pending",
            "cod_collected",
            "cod_refused",
        ],
        "FulfilmentStatusEnum": ["unfulfilled", "partially_fulfilled", "fulfilled"],
        "ReturnRequestStatusEnum": [
            "requested",
            "approved",
            "rejected",
            "received",
            "inspected",
            "closed",
        ],
        "ReturnRequestReasonCodeEnum": [
            "damaged",
            "defective",
            "wrong_item",
            "not_as_described",
            "changed_mind",
        ],
        "ShipmentTrackingStatusEnum": [
            "label_created",
            "dispatched",
            "in_transit",
            "delivered",
            "exception",
        ],
        "RefundKindEnum": ["full", "partial"],
        "RefundStatusEnum": ["pending", "processed", "failed"],
        "PaymentEventOutcomeEnum": ["applied", "refused", "recorded"],
        "RazorpayWebhookStatusEnum": ["ok", "duplicate"],
    }

    # Money/order/payment/fulfilment lifecycle fields that were bare strings.
    COMPONENT_ENUMS = {
        ("AdminOrderTransition", "status"): "OrderStatusEnum",
        ("AdminRefundReceipt", "status"): "OrderStatusEnum",
        ("AdminRefundReceipt", "payment_status"): "PaymentStatusEnum",
        ("AdminRefundRow", "kind"): "RefundKindEnum",
        ("AdminRefundRow", "status"): "RefundStatusEnum",
        ("ShipmentEvent", "status"): "ShipmentTrackingStatusEnum",
        ("VerifyPaymentResponse", "status"): "OrderStatusEnum",
        ("RazorpayWebhookResponse", "status"): "RazorpayWebhookStatusEnum",
        ("RazorpayWebhookResponse", "outcome"): "PaymentEventOutcomeEnum",
    }

    def setUp(self):
        self.assertTrue(COMMITTED_OPENAPI.is_file())
        self.document = yaml.safe_load(COMMITTED_OPENAPI.read_text(encoding="utf-8"))
        self.schemas = self.document["components"]["schemas"]

    def _export_order_properties(self):
        operation = self.document["paths"]["/api/v1/account/account/export/"]["get"]
        schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        return schema["properties"]["orders"]["items"]["properties"]

    def test_lifecycle_enum_components_keep_their_literal_vocabulary(self):
        for name, values in self.LIFECYCLE_ENUMS.items():
            with self.subTest(enum=name):
                self.assertEqual(self.schemas[name]["type"], "string")
                self.assertEqual(self.schemas[name]["enum"], values)

    def test_lifecycle_component_fields_reference_their_enum(self):
        for (component, prop), enum in self.COMPONENT_ENUMS.items():
            with self.subTest(field=f"{component}.{prop}"):
                self.assertEqual(
                    self.schemas[component]["properties"][prop],
                    {"$ref": REF + enum},
                )

    def test_account_export_lifecycle_fields_reference_their_enum(self):
        order = self._export_order_properties()
        refund = order["refunds"]["items"]["properties"]
        returned = order["returns"]["items"]["properties"]
        expected = {
            "status": "OrderStatusEnum",
            "payment_status": "PaymentStatusEnum",
            "fulfilment_status": "FulfilmentStatusEnum",
        }
        for prop, enum in expected.items():
            with self.subTest(field=f"orders[].{prop}"):
                self.assertEqual(order[prop], {"allOf": [{"$ref": REF + enum}]})
        for prop, enum in (("kind", "RefundKindEnum"), ("status", "RefundStatusEnum")):
            with self.subTest(field=f"refunds[].{prop}"):
                self.assertEqual(refund[prop], {"allOf": [{"$ref": REF + enum}]})
        for prop, enum in (
            ("status", "ReturnRequestStatusEnum"),
            ("reason_code", "ReturnRequestReasonCodeEnum"),
        ):
            with self.subTest(field=f"returns[].{prop}"):
                self.assertEqual(returned[prop], {"allOf": [{"$ref": REF + enum}]})

    def test_inventory_adjust_response_reason_is_the_request_vocabulary(self):
        self.assertEqual(
            self.schemas["InventoryAdjustResponse"]["properties"]["reason"],
            {"$ref": REF + "ReasonEnum"},
        )
        self.assertEqual(
            self.schemas["ReasonEnum"]["enum"],
            ["sale", "restock", "correction", "damage", "returned", "other"],
        )

    def test_nullable_product_slugs_declare_a_type_and_keep_blank(self):
        for component in ("Product", "_ProductWrite", "Patched_ProductWrite"):
            with self.subTest(component=component):
                slug = self.schemas[component]["properties"]["slug"]
                self.assertEqual(slug["type"], "string")
                self.assertTrue(slug["nullable"])
                self.assertEqual(
                    slug["oneOf"],
                    [
                        {
                            "type": "string",
                            "maxLength": 100,
                            "pattern": "^[-a-zA-Z0-9_]+$",
                        },
                        {"type": "string", "maxLength": 0},
                    ],
                )

    def test_register_email_declares_a_type_and_keeps_blank(self):
        email = self.schemas["Register"]["properties"]["email"]
        self.assertEqual(email["type"], "string")
        self.assertEqual(
            email["oneOf"],
            [
                {"type": "string", "format": "email", "maxLength": 254},
                {"type": "string", "maxLength": 0},
            ],
        )

    def test_product_facets_publish_their_three_keys(self):
        facets = self.schemas["ProductPage"]["properties"]["facets"]
        self.assertEqual(
            set(facets["properties"]), {"categories", "price_bounds", "sizes"}
        )
        category = facets["properties"]["categories"]["items"]
        self.assertEqual(set(category["properties"]), {"value", "count"})
        self.assertEqual(category["properties"]["count"]["type"], "integer")
        self.assertEqual(
            facets["properties"]["price_bounds"]["properties"],
            {
                "min": {"type": "string", "nullable": True},
                "max": {"type": "string", "nullable": True},
            },
        )
        self.assertEqual(facets["properties"]["sizes"]["items"], {"type": "integer"})

    def test_admin_health_payload_is_typed(self):
        operation = self.document["paths"]["/api/v1/admin/health/"]["get"]
        schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        self.assertEqual(schema["type"], "object")
        self.assertEqual(
            schema["properties"]["status"],
            {"type": "string", "enum": ["ok", "degraded"]},
        )
        self.assertEqual(
            schema["properties"]["checks"]["additionalProperties"],
            {"oneOf": [{"type": "boolean"}, {"type": "number"}, {"type": "string"}]},
        )
        self.assertEqual(
            schema["properties"]["pending_orders"],
            {"type": "integer", "nullable": True},
        )

    def test_documented_opaque_payloads_stay_opaque(self):
        # Deliberate by design (recon 2026-12-15): the signature-verified
        # Razorpay entity bag and the dynamic error details are not knowable.
        payload = self.schemas["RazorpayWebhookRequest"]["properties"]["payload"]
        self.assertEqual(payload["type"], "object")
        self.assertEqual(payload["additionalProperties"], {})
        self.assertEqual(
            self.schemas["ErrorEnvelope"]["properties"]["details"],
            {"type": "object", "additionalProperties": True},
        )


class S12ReleaseAssetTests(SimpleTestCase):
    """S12(a): release.yml attaches the committed schema to every Release."""

    def test_release_workflow_attaches_openapi_yaml(self):
        workflow = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(
            encoding="utf-8"
        )
        # Exact create-command lines: the asset path must ride the
        # `gh release create` invocation itself, not sit in a comment.
        self.assertIn('          gh release create "$GITHUB_REF_NAME" \\\n', workflow)
        self.assertIn("            $prerelease \\\n", workflow)
        self.assertIn("            backend/docs/openapi.yaml\n", workflow)
        create_at = workflow.index('gh release create "$GITHUB_REF_NAME"')
        asset_at = workflow.index("backend/docs/openapi.yaml")
        self.assertGreater(asset_at, create_at)


# Ids that only mean something inside this repository.
INTERNAL_ID = re.compile(
    r"\bR-\d|\bSPEC-|\bPR-?\d|\bT-20\d\d|#\d|\btask:|\[\d+\.\d+\]|\bspec \d|``|:func:"
    r"|\b[A-Z]-?\d{1,3}\b|\b(?:AUD|SC)-\d|\bPRISTINE-"
)
DESCRIPTION_WORDS = 60
# Operations an integrator meets first: each shows what a success looks like.
RESPONSE_EXAMPLE_REQUIRED = {
    "account_login_create",
    "account_mfa_confirm_create",
    "account_mfa_recovery_codes_create",
    "account_storefront_login_create",
    "store_products_retrieve",
    "store_products_retrieve_2",
    "store_cart_retrieve",
    "store_cart_create",
    "store_cart_partial_update",
    "store_cart_destroy",
    "store_orders_checkout_create",
    "store_orders_payment_create",
    "store_orders_payment_verify_create",
    "store_orders_guest_retrieve",
    "store_orders_guest_retrieve_2",
    "store_orders_retrieve",
    "store_orders_retrieve_2",
    "admin_orders_retrieve",
    "admin_orders_retrieve_2",
    "admin_orders_fulfill_create",
    "admin_orders_cancel_create",
    "admin_orders_refund_create",
    "admin_inventory_adjustments_create",
    "admin_products_bulk_price_create",
    "admin_products_bulk_stock_create",
    "admin_keys_list",
    "admin_keys_create",
    "admin_keys_revoke_create",
}
# Where the published schema is narrower than the wire (a shape fix, not a text
# one): login answers `access`/`cart_id`; `guest_token` and `refresh` are listed
# as required although most order responses and every cookie refresh omit them.
UNDECLARED_RESPONSE_KEYS = {
    "account_login_create",
    "account_storefront_login_create",
}
OPTIONAL_DESPITE_REQUIRED = {"guest_token", "refresh"}


def _as_json_schema(node, components, *, direction, strict):
    """One OpenAPI 3.0 schema as JSON Schema, for a request or a response."""
    if "$ref" in node:
        node = components[node["$ref"].rsplit("/", 1)[-1]]

    def convert(child):
        return _as_json_schema(child, components, direction=direction, strict=strict)

    out = {
        key: value
        for key, value in node.items()
        if key in ("type", "enum", "pattern", "maxLength", "minimum", "maximum")
    }
    for key in ("allOf", "oneOf", "anyOf"):
        if key in node:
            out[key] = [convert(child) for child in node[key]]
    if "items" in node:
        out["items"] = convert(node["items"])
    if "properties" in node:
        properties = node["properties"]
        out["properties"] = {name: convert(value) for name, value in properties.items()}
        ignored = "readOnly" if direction == "request" else "writeOnly"
        out["required"] = [
            name
            for name in node.get("required", [])
            if not properties[name].get(ignored)
            and name not in OPTIONAL_DESPITE_REQUIRED
        ]
        out["additionalProperties"] = not strict
    if node.get("nullable"):
        return {"anyOf": [out, {"type": "null"}]}
    return out


class OpenApiReadabilityTests(SimpleTestCase):
    """The published text is for a developer who has never seen this repo."""

    def setUp(self):
        self.document = yaml.safe_load(COMMITTED_OPENAPI.read_text(encoding="utf-8"))

    def _operations(self):
        for path, methods in self.document["paths"].items():
            for method, operation in methods.items():
                yield f"{method.upper()} {path}", operation

    def _texts(self, node, where="#"):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("summary", "description") and isinstance(value, str):
                    yield f"{where}/{key}", value
                else:
                    yield from self._texts(value, f"{where}/{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                yield from self._texts(value, f"{where}/{index}")

    def test_every_operation_has_a_summary_description_and_one_described_tag(self):
        tags = {tag["name"] for tag in self.document["tags"] if tag["description"]}
        for name, operation in self._operations():
            with self.subTest(name):
                self.assertTrue(operation.get("summary"), "no summary")
                self.assertTrue(operation.get("description"), "no description")
                self.assertEqual(len(operation.get("tags", [])), 1)
                self.assertIn(operation["tags"][0], tags)

    def test_key_operations_name_the_scope_the_view_enforces(self):
        generator = SchemaGenerator()
        generator.get_schema(request=None, public=True)
        scoped = 0
        for path, _, method, view in generator.endpoints:
            gates = [
                gate
                for gate in view.cls.permission_classes
                if isinstance(gate, type) and issubclass(gate, KeyScopePermission)
            ]
            if not gates:
                continue
            scope = gates[0].scopes.get(method)
            text = self.document["paths"][path][method.lower()]["description"]
            with self.subTest(f"{method} {path}"):
                if scope is None:
                    self.assertIn("API keys cannot", text)
                elif scope != PUBLIC:
                    self.assertTrue(text.endswith(f"API key scope: `{scope}`."), text)
                    scoped += 1
        self.assertGreater(scoped, 0)

    def test_internal_id_pattern_spares_ordinary_text(self):
        for text in ("AUD-025", "see F8.", "B04", "(S10)", "SC-3.6", "Q-S3"):
            with self.subTest(text):
                self.assertIsNotNone(INTERNAL_ID.search(text))
        for text in ("/api/v1/", "HMAC-SHA256", "UTF-8", "AUD 25", "a 503", "50 ml"):
            with self.subTest(text):
                self.assertIsNone(INTERNAL_ID.search(text))

    def test_text_is_short_and_free_of_internal_ids(self):
        for where, text in self._texts(self.document):
            with self.subTest(where):
                self.assertIsNone(INTERNAL_ID.search(text), text)
                # info.description is the start-here page, not one operation.
                if where != "#/info/description":
                    self.assertLessEqual(len(text.split()), DESCRIPTION_WORDS, text)

    def test_bodies_and_first_contact_responses_have_examples(self):
        published = {operation["operationId"] for _, operation in self._operations()}
        self.assertEqual(RESPONSE_EXAMPLE_REQUIRED - published, set())
        for name, operation in self._operations():
            with self.subTest(name):
                body = operation.get("requestBody", {}).get("content", {})
                if body:
                    self.assertIn("examples", body["application/json"])
                if operation["operationId"] in RESPONSE_EXAMPLE_REQUIRED:
                    self.assertTrue(
                        any(
                            "examples" in media
                            for code, response in operation["responses"].items()
                            if code.startswith("2")
                            for media in response.get("content", {}).values()
                        ),
                        "no success example",
                    )

    def _example(self, path, method, status):
        responses = self.document["paths"][path][method]["responses"]
        content = responses[status]["content"]["application/json"]
        return content["examples"]["Response"]["value"]

    def test_the_key_examples_agree_with_each_other(self):
        created = self._example("/api/v1/admin/keys/", "post", "201")
        self.assertEqual(created["api_key"]["prefix"], created["key"][:PREFIX_LENGTH])
        refund = self._example("/api/v1/admin/orders/{order_id}/refund/", "post", "201")
        self.assertLessEqual(
            Decimal(str(refund["refund"]["amount"])),
            Decimal(created["api_key"]["refund_limit"]),
        )

    def test_every_example_validates_against_its_own_schema(self):
        components = self.document["components"]["schemas"]
        checked = 0
        for name, operation in self._operations():
            bodies = [("request", operation.get("requestBody", {}))] + [
                ("response", response) for response in operation["responses"].values()
            ]
            for direction, body in bodies:
                for media in body.get("content", {}).values():
                    strict = not (
                        direction == "response"
                        and operation["operationId"] in UNDECLARED_RESPONSE_KEYS
                    )
                    validator = Draft202012Validator(
                        _as_json_schema(
                            media["schema"],
                            components,
                            direction=direction,
                            strict=strict,
                        )
                    )
                    for label, example in media.get("examples", {}).items():
                        with self.subTest(f"{name} {direction} {label}"):
                            errors = [
                                f"{list(error.path)}: {error.message}"
                                for error in validator.iter_errors(example["value"])
                            ]
                            self.assertEqual(errors, [])
                        checked += 1
        self.assertGreater(checked, len(RESPONSE_EXAMPLE_REQUIRED))
