"""Pins for the /api/v1/ namespace and the removed legacy mount (issue #79).

Spec §9 (lines 2573–2589) prescribes versioned routes under ``/api/v1/``
with four organizational prefixes — store, account, admin, webhooks — as
boundaries, not authorization substitutes. The legacy ``/api/`` aliases are
gone: the only survivor is the already-emailed restock-unsubscribe path
(cutover plan §7). These tests pin the one surface and the 404 envelope the
removal leaves behind.

The webhooks family is pinned positively since SPEC-1-06: it now holds the
payment gateway's endpoint. The endpoint's own behaviour (signature
verification, replay, reconciliation) is tested in ``orders/tests_webhooks.py``;
what belongs here is that the family §9 reserves is mounted, and where.
"""

import logging

from django.test import TestCase, override_settings
from django.urls import (
    NoReverseMatch,
    Resolver404,
    get_resolver,
    path,
    resolve,
    reverse,
)

from cart.views import cart_detail
from ops.health_probe import public_health
from ops.views import api_settings, audit_log, dashboard
from orders.webhooks import razorpay_webhook
from products.restock_views import restock_unsubscribe
from products.views import product_list

# The one 404 the standard envelope answers with for an unmatched path.
NOT_FOUND_BODY = b'{"error":"Not found.","code":"not_found","details":{}}'


def _boom_view(request):
    raise RuntimeError("boom-pr379")


# Only for the 500-carries-no-headers pin; not mounted in the real urlconf.
urlpatterns = [
    path("api/boom379/", _boom_view),
    path("api/v1/boom379/", _boom_view),
]


class _ListHandler(logging.Handler):
    """Collect records so a test can inspect what was logged."""

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


class V1NamespacePinTests(TestCase):
    """The one API surface: v1 resolves, the legacy mount is gone."""

    def test_v1_routes_reverse_under_spec_prefixes(self):
        cases = {
            "v1:store:product-list": "/api/v1/store/products/",
            "v1:store:cart-detail": "/api/v1/store/cart/",
            "v1:store:create-order": "/api/v1/store/orders/checkout/",
            "v1:store:config": "/api/v1/store/config/",
            "v1:account:register": "/api/v1/account/register/",
            "v1:admin:dashboard": "/api/v1/admin/dashboard/",
            "v1:admin:audit-log": "/api/v1/admin/audit-log/",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(reverse(name), expected)

    def test_legacy_names_no_longer_reverse(self):
        for name in (
            "product-list",
            "cart-detail",
            "create-order",
            "api-settings",
            "register",
        ):
            with self.subTest(name=name):
                with self.assertRaises(NoReverseMatch):
                    reverse(name)

    def test_v1_paths_resolve_to_their_views(self):
        pairs = [
            ("/api/v1/store/products/", product_list),
            ("/api/v1/store/cart/", cart_detail),
            ("/api/v1/store/config/", api_settings),
            ("/api/v1/admin/dashboard/", dashboard),
            ("/api/v1/admin/audit-log/", audit_log),
        ]
        for url_path, view in pairs:
            with self.subTest(path=url_path):
                self.assertIs(resolve(url_path).func, view)

    def test_legacy_paths_are_unmatched(self):
        for url_path in (
            "/api/products/",
            "/api/cart/",
            "/api/orders/checkout/",
            "/api/settings/",
            "/api/accounts/register/",
            "/api/admin/orders/",
            "/api/admin/inventory/adjustments/",
            "/api/shipping/estimate/",
            "/api/nope-xyz-71/",
        ):
            with self.subTest(path=url_path):
                with self.assertRaises(Resolver404):
                    resolve(url_path)
                # The Sunset promise went with the mount: a legacy 404 must
                # carry none of its headers back.
                response = self.client.get(url_path)
                self.assertEqual(response.status_code, 404)
                self.assertIsNone(response.get("Deprecation"))
                self.assertIsNone(response.get("Sunset"))
                self.assertIsNone(response.get("Link"))

    def test_kept_restock_alias_still_resolves(self):
        self.assertIs(
            resolve("/api/products/restock-unsubscribe/").func,
            restock_unsubscribe,
        )
        legacy = self.client.get("/api/products/restock-unsubscribe/")
        v1 = self.client.get("/api/v1/store/products/restock-unsubscribe/")
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(v1.status_code, 200)
        self.assertEqual(legacy.content, v1.content)
        for response in (legacy, v1):
            self.assertIsNone(response.get("Deprecation"))
            self.assertIsNone(response.get("Sunset"))
            self.assertIsNone(response.get("Link"))

    def test_no_legacy_api_pattern_remains_mounted(self):
        def walk(patterns, prefix=""):
            for pattern in patterns:
                if hasattr(pattern, "url_patterns"):
                    yield from walk(pattern.url_patterns, prefix + str(pattern.pattern))
                else:
                    yield prefix + str(pattern.pattern)

        api = [p for p in walk(get_resolver().url_patterns) if p.startswith("api/")]
        offenders = [
            p
            for p in api
            if not p.startswith("api/v1/") and p != "api/products/restock-unsubscribe/"
        ]
        self.assertEqual(offenders, [])
        self.assertIn("api/v1/store/products/", api)
        self.assertIn("api/products/restock-unsubscribe/", api)

    def test_webhooks_family_carries_the_payment_webhook_endpoint(self):
        # §9 line 2587 reserves /api/v1/webhooks/; SPEC-1-06 mounted the
        # gateway's endpoint there. Pin the path the provider is configured
        # with, in both directions, so a moved mount fails loudly here rather
        # than silently in Razorpay's dashboard.
        self.assertEqual(
            reverse("v1:webhooks:razorpay-webhook"),
            "/api/v1/webhooks/razorpay/",
        )
        self.assertIs(
            resolve("/api/v1/webhooks/razorpay/").func,
            razorpay_webhook,
        )

    def test_legacy_404_is_the_envelope_without_deprecation_headers(self):
        # The Sunset promise left with the mount: the surviving invariant is
        # the ordinary 404 envelope, with none of the three headers on it.
        for url_path in (
            "/api/settings/",
            "/api/products/",
            "/api/cart/",
            "/api/orders/checkout/",
            "/api/accounts/register/",
            "/api/admin/orders/",
            "/api/admin/inventory/adjustments/",
            "/api/shipping/estimate/",
            "/api/nope-xyz-71/",
        ):
            with self.subTest(path=url_path):
                response = self.client.get(url_path)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response["Content-Type"], "application/json")
                self.assertEqual(response.content, NOT_FOUND_BODY)
                self.assertIsNone(response.get("Deprecation"))
                self.assertIsNone(response.get("Sunset"))
                self.assertIsNone(response.get("Link"))

    def test_legacy_paths_are_plain_404s_for_head_options_and_crlf(self):
        for method in ("get", "head", "options"):
            for url_path in ("/api/settings/", "/api/products/"):
                with self.subTest(method=method, path=url_path):
                    response = getattr(self.client, method)(url_path)
                    self.assertEqual(response.status_code, 404)
                    self.assertIsNone(response.get("Deprecation"))
                    self.assertIsNone(response.get("Sunset"))
                    self.assertIsNone(response.get("Link"))
        # No APPEND_SLASH redirect may resurrect the slashless form.
        slashless = self.client.get("/api/settings")
        self.assertEqual(slashless.status_code, 404)
        self.assertIsNone(slashless.get("Deprecation"))
        # A CRLF payload cannot forge a header or split a log line.
        crlf = self.client.get("/api/products/foo%0d%0aforged/")
        self.assertEqual(crlf.status_code, 404)
        self.assertEqual(crlf.content, NOT_FOUND_BODY)
        self.assertIsNone(crlf.get("Deprecation"))
        self.assertIsNone(crlf.get("Sunset"))
        self.assertIsNone(crlf.get("Link"))

    def test_legacy_requests_emit_no_census_log_and_leak_no_secrets(self):
        handler = _ListHandler()
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            legacy = self.client.get(
                "/api/settings/?token=QUERY-SECRET-XYZ",
                HTTP_AUTHORIZATION="Bearer HEADER-SECRET-XYZ",
            )
            v1 = self.client.get("/api/v1/store/config/")
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        self.assertEqual(legacy.status_code, 404)
        self.assertEqual(v1.status_code, 200)
        messages = [record.getMessage() for record in handler.records]
        self.assertEqual(
            [message for message in messages if message.startswith("legacy_api_hit")],
            [],
        )
        output = "\n".join(messages)
        self.assertNotIn("QUERY-SECRET-XYZ", output)
        self.assertNotIn("HEADER-SECRET-XYZ", output)

    def test_restock_alias_serves_identically_to_v1_without_legacy_headers(self):
        legacy = self.client.get("/api/products/restock-unsubscribe/")
        v1 = self.client.get("/api/v1/store/products/restock-unsubscribe/")
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(v1.status_code, 200)
        self.assertEqual(legacy.content, v1.content)
        for response in (legacy, v1):
            self.assertIsNone(response.get("Deprecation"))
            self.assertIsNone(response.get("Sunset"))
            self.assertIsNone(response.get("Link"))
        self.assertIs(
            resolve("/api/products/restock-unsubscribe/").func,
            resolve("/api/v1/store/products/restock-unsubscribe/").func,
        )

    def test_v1_twins_resolve_where_the_legacy_mapping_used_to(self):
        # The mapping table is gone; its targets are still real routes and the
        # legacy twins are unmatched (no redirect, no silent alias).
        pairs = (
            ("/api/settings/", "/api/v1/store/config/"),
            ("/api/accounts/login/", "/api/v1/account/login/"),
            ("/api/admin/orders/", "/api/v1/admin/orders/"),
            ("/api/admin/orders/3/refund/", "/api/v1/admin/orders/3/refund/"),
            (
                "/api/admin/inventory/adjustments/",
                "/api/v1/admin/inventory/adjustments/",
            ),
            ("/api/products/", "/api/v1/store/products/"),
            ("/api/cart/", "/api/v1/store/cart/"),
            ("/api/orders/checkout/", "/api/v1/store/orders/checkout/"),
            ("/api/shipping/estimate/", "/api/v1/store/shipping/estimate/"),
        )
        for legacy_path, v1_path in pairs:
            with self.subTest(legacy=legacy_path):
                with self.assertRaises(Resolver404):
                    resolve(legacy_path)
                self.assertTrue(resolve(v1_path))
        # The one kept alias resolves on both mounts to the same view.
        self.assertIs(
            resolve("/api/products/restock-unsubscribe/").func,
            resolve("/api/v1/store/products/restock-unsubscribe/").func,
        )
        # The two paths the mapping deliberately left alone keep their own
        # answers: an unknown legacy path 404s, /health/ is not an API route.
        self.assertEqual(self.client.get("/api/nope-xyz-71/").status_code, 404)
        public_health.reset()
        self.assertEqual(self.client.get("/health/").status_code, 200)

    def test_admin_health_and_500_carry_no_legacy_headers(self):
        for url, status in (("/admin/", 302), ("/health/", 200)):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, status)
                self.assertIsNone(response.get("Deprecation"))
                self.assertIsNone(response.get("Sunset"))
                self.assertIsNone(response.get("Link"))
        self.client.raise_request_exception = False
        with override_settings(ROOT_URLCONF="config.tests", DEBUG=False):
            legacy_500 = self.client.get("/api/boom379/")
            v1_500 = self.client.get("/api/v1/boom379/")
        for response in (legacy_500, v1_500):
            self.assertEqual(response.status_code, 500)
            self.assertIsNone(response.get("Deprecation"))
            self.assertIsNone(response.get("Sunset"))
            self.assertIsNone(response.get("Link"))
