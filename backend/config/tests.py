"""Dual-mount pins for the /api/v1/ namespace (SPEC-9-02, spec §9 R-9.0).

Spec §9 (lines 2573–2589) prescribes versioned routes under ``/api/v1/``
with four organizational prefixes — store, account, admin, webhooks — as
boundaries, not authorization substitutes. These tests pin that both URL
families resolve to the identical view callables (the v1 mounts reuse the
legacy urlconf objects — no view duplication) and that the legacy aliases
stay alive until the coordinated frontend base-URL cutover (S9 ledger
note).

The webhooks family is pinned positively since SPEC-1-06: it now holds the
payment gateway's endpoint. It was previously pinned as reserved-but-unrouted
(a ``Resolver404`` assertion that no webhook endpoint existed yet) — that pin
asserted the absence of the thing this task built, so it was replaced by the
routing assertion its own comment promised. The endpoint's own behaviour
(signature verification, replay, reconciliation) is tested in
``orders/tests_webhooks.py``; what belongs here is that the family §9 reserves
is mounted, and where.
"""

import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from django.test import TestCase, override_settings
from django.urls import path, resolve, reverse

from accounts.views import register
from cart.views import cart_detail
from common.middleware import (
    is_deprecated_legacy_api_path,
    log_safe,
    v1_path_for_legacy_path,
)
from ops.views import api_settings, audit_log, dashboard
from orders.views.checkout import create_order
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
    """Pin both URL families to identical callables, per family."""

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

    def test_legacy_reverse_unaffected_by_v1_mount(self):
        # reverse() callers (e.g. password-reset emails) must keep producing
        # legacy paths until the frontend cutover is coordinated.
        cases = {
            "product-list": "/api/products/",
            "cart-detail": "/api/cart/",
            "create-order": "/api/orders/checkout/",
            "api-settings": "/api/settings/",
            "register": "/api/accounts/register/",
            "admin-dashboard": "/admin/dashboard/",
            "admin-audit-log": "/admin/audit-log/",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(reverse(name), expected)

    def test_dual_mount_resolves_to_identical_callables(self):
        pairs = [
            ("/api/products/", "/api/v1/store/products/", product_list),
            ("/api/cart/", "/api/v1/store/cart/", cart_detail),
            ("/api/orders/checkout/", "/api/v1/store/orders/checkout/", create_order),
            ("/api/settings/", "/api/v1/store/config/", api_settings),
            ("/api/accounts/register/", "/api/v1/account/register/", register),
            ("/admin/dashboard/", "/api/v1/admin/dashboard/", dashboard),
            ("/admin/audit-log/", "/api/v1/admin/audit-log/", audit_log),
        ]
        for legacy_path, v1_path, view in pairs:
            with self.subTest(v1_path=v1_path):
                self.assertIs(resolve(v1_path).func, view)
                self.assertIs(resolve(legacy_path).func, view)

    def test_legacy_alias_still_serves_the_same_payload(self):
        # Live end-to-end alias proof on the public settings reader: the
        # legacy path and the v1 path return the same JSON body.
        legacy = self.client.get("/api/settings/")
        v1 = self.client.get("/api/v1/store/config/")
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(v1.status_code, 200)
        self.assertEqual(legacy.json(), v1.json())

    def test_versioned_mount_body_is_byte_identical_to_the_legacy_alias(self):
        # The parsed-JSON pin above is blind to the wire: key order, spacing
        # and encoding all vanish through .json(). A versioned mount that
        # re-serialised the same object would keep the alias equivalent while
        # breaking byte-pinned clients, so the cross-mount contract is pinned
        # on the response bytes themselves.
        legacy = self.client.get("/api/settings/")
        v1 = self.client.get("/api/v1/store/config/")
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(v1.status_code, 200)
        self.assertEqual(legacy.content, v1.content)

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
    """PR1 (#79): legacy aliases serve identically but carry the sunset."""

    def test_legacy_settings_headers_literal_and_v1_twin_clean(self):
        legacy = self.client.get("/api/settings/")
        v1 = self.client.get("/api/v1/store/config/")
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(legacy.get("Deprecation"), "@1814313600")
        self.assertEqual(legacy.get("Sunset"), "Wed, 30 Jun 2027 00:00:00 GMT")
        self.assertEqual(
            legacy.get("Link"), '</api/v1/store/config/>; rel="successor-version"'
        )
        self.assertEqual(v1.status_code, 200)
        self.assertIsNone(v1.get("Deprecation"))
        self.assertIsNone(v1.get("Sunset"))
        self.assertIsNone(v1.get("Link"))
        self.assertEqual(legacy.content, v1.content)

    def test_legacy_products_headers_and_byte_identical_v1_twin(self):
        legacy = self.client.get("/api/products/")
        v1 = self.client.get("/api/v1/store/products/")
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(legacy.get("Deprecation"), "@1814313600")
        self.assertEqual(legacy.get("Sunset"), "Wed, 30 Jun 2027 00:00:00 GMT")
        self.assertEqual(
            legacy.get("Link"),
            '</api/v1/store/products/>; rel="successor-version"',
        )
        self.assertEqual(v1.status_code, legacy.status_code)
        self.assertIsNone(v1.get("Deprecation"))
        self.assertIsNone(v1.get("Sunset"))
        self.assertIsNone(v1.get("Link"))
        self.assertEqual(legacy.content, v1.content)

    def test_legacy_hit_log_record_fields_without_secrets(self):
        with self.assertLogs("common.middleware", level="INFO") as logs:
            response = self.client.get(
                "/api/settings/?token=QUERY-SECRET-XYZ",
                HTTP_AUTHORIZATION="Bearer HEADER-SECRET-XYZ",
            )
        self.assertEqual(response.status_code, 200)
        records = [
            record
            for record in logs.records
            if record.getMessage().startswith("legacy_api_hit")
        ]
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.legacy_method, "GET")
        self.assertEqual(record.legacy_path, "/api/settings/")
        self.assertEqual(record.legacy_status, 200)
        self.assertEqual(record.legacy_v1_path, "/api/v1/store/config/")
        self.assertEqual(record.legacy_remove_by, "2027-06-30")
        output = "\n".join(logs.output)
        self.assertIn("method=GET", output)
        self.assertIn("path=/api/settings/", output)
        self.assertIn("status=200", output)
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
            datetime.fromtimestamp(int(value[1:]), tz=timezone.utc),
            datetime(2027, 6, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(
            parsedate_to_datetime(response.get("Sunset")),
            datetime(2027, 6, 30, tzinfo=timezone.utc),
        )

    def test_head_options_and_redirect_carry_deprecation_headers(self):
        for method in ("head", "options"):
            with self.subTest(method=method):
                response = getattr(self.client, method)("/api/settings/")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get("Deprecation"), "@1814313600")
                self.assertEqual(
                    response.get("Sunset"), "Wed, 30 Jun 2027 00:00:00 GMT"
                )
        redirect = self.client.get("/api/settings")
        self.assertEqual(redirect.status_code, 301)
        self.assertEqual(redirect.get("Location"), "/api/settings/")
        self.assertEqual(redirect.get("Deprecation"), "@1814313600")
        self.assertEqual(redirect.get("Sunset"), "Wed, 30 Jun 2027 00:00:00 GMT")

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
