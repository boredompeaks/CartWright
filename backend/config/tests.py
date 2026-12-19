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

from django.test import TestCase
from django.urls import (
    NoReverseMatch,
    Resolver404,
    get_resolver,
    resolve,
    reverse,
)

from cart.views import cart_detail
from ops.views import api_settings, audit_log, dashboard
from orders.webhooks import razorpay_webhook
from products.restock_views import restock_unsubscribe
from products.views import product_list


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
