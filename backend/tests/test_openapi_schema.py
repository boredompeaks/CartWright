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
"""

import difflib
import os
import re
import subprocess
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path

import yaml
from django.conf import settings
from django.test import SimpleTestCase

import config.settings as config_settings
from common.testing import ApiTestCase
from config.openapi import only_v1_endpoints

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


class OpenApiSidecarSurfaceTests(ApiTestCase):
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
