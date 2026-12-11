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

from django.test import TestCase
from django.urls import resolve, reverse

from accounts.views import register
from cart.views import cart_detail
from ops.views import api_settings, audit_log, dashboard
from orders.views.checkout import create_order
from orders.webhooks import razorpay_webhook
from products.views import product_list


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
