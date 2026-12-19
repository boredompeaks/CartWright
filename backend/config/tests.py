"""Pins for the /api/v1/ namespace and the removed legacy mount (issue #79 PR6).

Spec §9 (lines 2573–2589) prescribes versioned routes under ``/api/v1/``
with four organizational prefixes — store, account, admin, webhooks — as
boundaries, not authorization substitutes. The legacy ``/api/`` aliases are
gone: the only survivor is the already-emailed restock-unsubscribe path
(cutover plan §7). These tests pin the one surface, the 404 envelope the
removal leaves behind, and the PR1 sunset signal that still answers there.

The webhooks family is pinned positively since SPEC-1-06: it now holds the
payment gateway's endpoint. The endpoint's own behaviour (signature
verification, replay, reconciliation) is tested in ``orders/tests_webhooks.py``;
what belongs here is that the family §9 reserves is mounted, and where.
"""

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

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
from common.middleware import (
    is_deprecated_legacy_api_path,
    log_safe,
    v1_path_for_legacy_path,
)
from ops.views import api_settings, audit_log, dashboard
from orders.webhooks import razorpay_webhook
from products.restock_views import restock_unsubscribe
from products.views import product_list


def _boom_view(request):
    raise RuntimeError("boom-pr274-delta1")


# PR274-delta1: boom urlconf exists only for the 500-carries-headers pin.
urlpatterns = [
    path("api/boom274/", _boom_view),
    path("api/v1/boom274/", _boom_view),
]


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
        ):
            with self.subTest(path=url_path):
                with self.assertRaises(Resolver404):
                    resolve(url_path)

    def test_kept_restock_alias_still_resolves(self):
        self.assertIs(
            resolve("/api/products/restock-unsubscribe/").func,
            restock_unsubscribe,
        )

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


class LegacyAPIDeprecationTests(TestCase):
    """PR1 signal still answers under the removed legacy paths (#79 PR6)."""

    def test_removed_legacy_settings_404_still_carries_the_sunset(self):
        legacy = self.client.get("/api/settings/")
        v1 = self.client.get("/api/v1/store/config/")
        self.assertEqual(legacy.status_code, 404)
        self.assertEqual(legacy.get("Deprecation"), "@1814313600")
        self.assertEqual(legacy.get("Sunset"), "Wed, 30 Jun 2027 00:00:00 GMT")
        self.assertEqual(
            legacy.get("Link"), '</api/v1/store/config/>; rel="successor-version"'
        )
        self.assertEqual(v1.status_code, 200)
        self.assertIsNone(v1.get("Deprecation"))
        self.assertIsNone(v1.get("Sunset"))
        self.assertIsNone(v1.get("Link"))

    def test_removed_legacy_products_404_still_carries_the_sunset(self):
        legacy = self.client.get("/api/products/")
        v1 = self.client.get("/api/v1/store/products/")
        self.assertEqual(legacy.status_code, 404)
        self.assertEqual(legacy.get("Deprecation"), "@1814313600")
        self.assertEqual(legacy.get("Sunset"), "Wed, 30 Jun 2027 00:00:00 GMT")
        self.assertEqual(
            legacy.get("Link"),
            '</api/v1/store/products/>; rel="successor-version"',
        )
        self.assertEqual(v1.status_code, 200)
        self.assertIsNone(v1.get("Deprecation"))
        self.assertIsNone(v1.get("Sunset"))
        self.assertIsNone(v1.get("Link"))

    def test_legacy_hit_log_record_fields_without_secrets(self):
        with self.assertLogs("common.middleware", level="INFO") as logs:
            response = self.client.get(
                "/api/settings/?token=QUERY-SECRET-XYZ",
                HTTP_AUTHORIZATION="Bearer HEADER-SECRET-XYZ",
            )
        self.assertEqual(response.status_code, 404)
        records = [
            record
            for record in logs.records
            if record.getMessage().startswith("legacy_api_hit")
        ]
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.legacy_method, "GET")
        self.assertEqual(record.legacy_path, "/api/settings/")
        self.assertEqual(record.legacy_status, 404)
        self.assertEqual(record.legacy_v1_path, "/api/v1/store/config/")
        self.assertEqual(record.legacy_remove_by, "2027-06-30")
        output = "\n".join(logs.output)
        self.assertIn("method=GET", output)
        self.assertIn("path=/api/settings/", output)
        self.assertIn("status=404", output)
        self.assertIn("v1_path=/api/v1/store/config/", output)
        self.assertNotIn("QUERY-SECRET-XYZ", output)
        self.assertNotIn("HEADER-SECRET-XYZ", output)

    def test_v1_hit_emits_no_legacy_log(self):
        with self.assertNoLogs("common.middleware", level="INFO"):
            response = self.client.get("/api/v1/store/config/")
        self.assertEqual(response.status_code, 200)

    def test_unknown_legacy_404_is_deprecated_without_link(self):
        with self.assertLogs("common.middleware", level="INFO") as logs:
            response = self.client.get("/api/nope-xyz-71/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get("Deprecation"), "@1814313600")
        self.assertEqual(response.get("Sunset"), "Wed, 30 Jun 2027 00:00:00 GMT")
        self.assertIsNone(response.get("Link"))
        self.assertIn("v1_path=-", "\n".join(logs.output))

    def test_kept_restock_alias_serves_identically_without_sunset(self):
        with self.assertNoLogs("common.middleware", level="INFO"):
            legacy = self.client.get("/api/products/restock-unsubscribe/")
        v1 = self.client.get("/api/v1/store/products/restock-unsubscribe/")
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(v1.status_code, 200)
        self.assertEqual(legacy.content, v1.content)
        self.assertIsNone(legacy.get("Deprecation"))
        self.assertIsNone(legacy.get("Sunset"))
        self.assertIsNone(legacy.get("Link"))
        self.assertIs(
            resolve("/api/products/restock-unsubscribe/").func, restock_unsubscribe
        )
        self.assertIs(
            resolve("/api/v1/store/products/restock-unsubscribe/").func,
            restock_unsubscribe,
        )

    def test_v1_path_mapping_literals(self):
        cases = {
            "/api/settings/": "/api/v1/store/config/",
            "/api/accounts/login/": "/api/v1/account/login/",
            "/api/admin/orders/": "/api/v1/admin/orders/",
            "/api/admin/orders/3/refund/": "/api/v1/admin/orders/3/refund/",
            "/api/admin/inventory/adjustments/": "/api/v1/admin/inventory/adjustments/",
            "/api/products/": "/api/v1/store/products/",
            "/api/cart/": "/api/v1/store/cart/",
            "/api/orders/checkout/": "/api/v1/store/orders/checkout/",
            "/api/shipping/estimate/": "/api/v1/store/shipping/estimate/",
            "/api/products/restock-unsubscribe/": "/api/v1/store/products/restock-unsubscribe/",
            "/api/nope-xyz-71/": "",
            "/health/": "",
        }
        for legacy_path, expected in cases.items():
            with self.subTest(legacy_path=legacy_path):
                self.assertEqual(v1_path_for_legacy_path(legacy_path), expected)

    def test_log_safe_escapes_line_breaks(self):
        self.assertEqual(log_safe("/api/settings/"), "/api/settings/")
        self.assertEqual(log_safe("a\r\nb\tc"), r"a\x0d\x0ab\x09c")
        self.assertNotIn("\r", log_safe("a\r\nb"))
        self.assertNotIn("\n", log_safe("a\r\nb"))

    def test_crlf_legacy_path_single_log_record_and_no_500(self):
        with self.assertLogs("common.middleware", level="INFO") as logs:
            response = self.client.get("/api/products/foo%0d%0aforged/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get("Deprecation"), "@1814313600")
        self.assertEqual(response.get("Sunset"), "Wed, 30 Jun 2027 00:00:00 GMT")
        records = [
            record
            for record in logs.records
            if record.getMessage().startswith("legacy_api_hit")
        ]
        self.assertEqual(len(records), 1)
        self.assertNotIn("\r", records[0].getMessage())
        self.assertNotIn("\n", records[0].getMessage())
        self.assertNotIn("\nforged", "\n".join(logs.output))

    def test_deprecated_path_classification_literals(self):
        cases = {
            "/api/settings/": True,
            "/api/products/": True,
            "/api/nope-xyz-71/": True,
            "/api/v1/store/config/": False,
            "/api/v1": False,
            "/api/products/restock-unsubscribe/": False,
            "/api/products/restock-unsubscribe": False,
            "/health/": False,
            "/admin/dashboard/": False,
        }
        for url_path, expected in cases.items():
            with self.subTest(path=url_path):
                self.assertEqual(is_deprecated_legacy_api_path(url_path), expected)

    def test_deprecation_is_rfc9745_sf_date_for_removal_instant(self):
        response = self.client.get("/api/settings/")
        value = response.get("Deprecation")
        self.assertEqual(value, "@1814313600")
        self.assertIsNotNone(re.fullmatch(r"@\d{10}", value))
        self.assertEqual(
            datetime.fromtimestamp(int(value[1:]), tz=UTC),
            datetime(2027, 6, 30, tzinfo=UTC),
        )
        self.assertEqual(
            parsedate_to_datetime(response.get("Sunset")),
            datetime(2027, 6, 30, tzinfo=UTC),
        )

    def test_head_and_options_on_a_removed_legacy_path_carry_the_sunset(self):
        for method in ("head", "options"):
            with self.subTest(method=method):
                response = getattr(self.client, method)("/api/settings/")
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.get("Deprecation"), "@1814313600")
                self.assertEqual(
                    response.get("Sunset"), "Wed, 30 Jun 2027 00:00:00 GMT"
                )
        slashless = self.client.get("/api/settings")
        self.assertEqual(slashless.status_code, 404)
        self.assertEqual(slashless.get("Deprecation"), "@1814313600")

    def test_unhandled_500_legacy_carries_headers_v1_clean(self):
        self.client.raise_request_exception = False
        with override_settings(ROOT_URLCONF="config.tests", DEBUG=False):
            legacy = self.client.get("/api/boom274/")
            v1 = self.client.get("/api/v1/boom274/")
        self.assertEqual(legacy.status_code, 500)
        self.assertEqual(legacy.get("Deprecation"), "@1814313600")
        self.assertEqual(legacy.get("Sunset"), "Wed, 30 Jun 2027 00:00:00 GMT")
        self.assertEqual(v1.status_code, 500)
        self.assertIsNone(v1.get("Deprecation"))
        self.assertIsNone(v1.get("Sunset"))
        self.assertIsNone(v1.get("Link"))

    def test_admin_and_health_carry_no_deprecation_headers(self):
        for url, status in (("/admin/", 302), ("/health/", 200)):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, status)
                self.assertIsNone(response.get("Deprecation"))
                self.assertIsNone(response.get("Sunset"))
                self.assertIsNone(response.get("Link"))
