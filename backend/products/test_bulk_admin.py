"""Atomic admin bulk price/stock: hand-oracle API tests, admin batch pin, PG races."""

import threading
import time
from datetime import timedelta
from decimal import Decimal
from unittest import mock, skipUnless

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Group, User
from django.db import OperationalError, close_old_connections, connection, transaction
from django.test import TransactionTestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from common.models import AuditEvent
from common.roles import ROLE_ADMIN, ROLE_CATALOGUE, ROLE_INVENTORY
from common.testing import ApiTestCase
from orders.inventory import commit_order_sale
from orders.models import Order, OrderItem
from products import views as products_views
from products.models import Product, ProductVariant, StockMovement, StockReservation

TEST_PASSWORD = "S3cure-Passphrase!"
BULK_PRICE_URL = "/api/v1/admin/products/bulk-price/"
BULK_STOCK_URL = "/api/v1/admin/products/bulk-stock/"
ADMIN_PRODUCT_URL = "/admin/products/product/"
SINGLE_ADJUST_URL = "/api/v1/admin/inventory/adjustments/"

RAW_BODIES = ("[]", "[1,2]", "42", '"hello"', "null", "true")


def _role_user(role, username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def _bare_product(slug, *, price="10.00", stock=0, name="Bare Product"):
    return Product.objects.create(
        name=name,
        slug=slug,
        description="d",
        price=Decimal(price),
        size=50,
        stock=stock,
        category="Floral",
    )


def _variant_product(slug, variants, *, price="10.00", name="Variant Product"):
    product = Product.objects.create(
        name=name,
        slug=slug,
        description="d",
        price=Decimal(price),
        size=50,
        stock=0,
        category="Floral",
    )
    for variant in variants:
        ProductVariant.objects.create(product=product, **variant)
    return product


@tag("products")
class AdminBulkAdjustAtomicTests(ApiTestCase):
    """The Django-admin bulk adjust_stock action commits all rows or none."""

    def setUp(self):
        User.objects.create_superuser(
            "bulk-admin", "bulk-admin@example.com", TEST_PASSWORD
        )
        self.assertTrue(
            self.client.login(username="bulk-admin", password=TEST_PASSWORD)
        )

    def _post_action(self, products, delta="-5", reason="damage", note="batch"):
        return self.client.post(
            ADMIN_PRODUCT_URL,
            {
                "action": "adjust_stock",
                "_selected_action": [str(product.pk) for product in products],
                "select_across": "0",
                "apply": "1",
                "delta": delta,
                "reason": reason,
                "note": note,
            },
            follow=True,
        )

    def test_later_below_zero_item_rolls_back_earlier_admin_adjustment(self):
        older = _bare_product("admin-atomic-older", stock=10, name="Older Fail")
        newer = _bare_product("admin-atomic-newer", stock=1, name="Newer Success")
        # Base admin ordering is -created_at, so it fails the newer row first
        # and still commits the older one in its per-item loop; head locks by
        # id ascending and rolls the older row back when the newer one fails.
        Product.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        res = self._post_action([newer, older])
        self.assertEqual(res.status_code, 200)
        newer.refresh_from_db()
        older.refresh_from_db()
        self.assertEqual(newer.stock, 1)
        self.assertEqual(older.stock, 10)
        self.assertEqual(StockMovement.objects.filter(product=newer).count(), 0)
        self.assertEqual(StockMovement.objects.filter(product=older).count(), 0)

    def test_all_valid_admin_batch_adjusts_every_selected_product(self):
        first = _bare_product("admin-valid-1", stock=10, name="Valid One")
        second = _bare_product("admin-valid-2", stock=5, name="Valid Two")
        res = self._post_action([first, second], delta="-2", reason="damage", note="ok")
        self.assertEqual(res.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.stock, 8)
        self.assertEqual(second.stock, 3)
        self.assertEqual(StockMovement.objects.count(), 2)
        for product, after in ((first, 8), (second, 3)):
            movement = StockMovement.objects.get(product=product)
            self.assertEqual(movement.delta, -2)
            self.assertEqual(movement.stock_after, after)
            self.assertEqual(movement.reason, "damage")
            self.assertEqual(movement.note, "ok")

    def test_ambiguous_variant_item_rolls_back_the_earlier_admin_adjustment(self):
        earlier = _bare_product(
            "admin-ambiguous-earlier", stock=10, name="Earlier Success"
        )
        later = _variant_product(
            "admin-ambiguous-later",
            [{"name": "A", "sku": "amb-a", "price": Decimal("1.00"), "stock": 2}],
            name="Ambiguous Fail",
        )
        # A second variant makes the product ambiguous for an implicit-variant
        # action (the admin action carries no variant selector).
        ProductVariant.objects.create(
            product=later,
            name="B",
            sku="amb-b",
            price=Decimal("1.00"),
            stock=1,
        )
        # Head iterates id ascending: `earlier` is adjusted before `later`
        # refuses, so this only passes when the refusal rolls the earlier
        # adjustment back. Base catches the ValueError and commits `earlier`.
        res = self._post_action([earlier, later], delta="1", reason="restock")
        self.assertEqual(res.status_code, 200)
        earlier.refresh_from_db()
        later.refresh_from_db()
        self.assertEqual(earlier.stock, 10)
        self.assertEqual(later.variants.get(name="A").stock, 2)
        self.assertEqual(later.variants.get(name="B").stock, 1)
        self.assertEqual(StockMovement.objects.count(), 0)


@tag("products")
class BulkPriceApiTests(ApiTestCase):
    URL = BULK_PRICE_URL

    def setUp(self):
        self.catmgr = _role_user(ROLE_CATALOGUE, "bulk-price-cat")
        self.invmgr = _role_user(ROLE_INVENTORY, "bulk-price-inv")
        self.admin_user = _role_user(ROLE_ADMIN, "bulk-price-admin")
        # A migrated pre-variant product: one "Default" variant.
        self.legacy = _variant_product(
            "price-legacy",
            [{"name": "Default", "sku": "price-legacy-d", "price": Decimal("10.00")}],
            name="Legacy Oud",
        )
        self.sole = _variant_product(
            "price-sole",
            [
                {
                    "name": "Only",
                    "sku": "price-sole-only",
                    "price": Decimal("5.00"),
                    "stock": 2,
                },
                {
                    "name": "Retired",
                    "sku": "price-sole-retired",
                    "price": Decimal("1.00"),
                    "stock": 1,
                    "is_active": False,
                },
            ],
            price="5.00",
            name="Sole Rose",
        )
        self.sole_variant = self.sole.variants.get(name="Only")
        self.multi = _variant_product(
            "price-multi",
            [
                {
                    "name": "Small",
                    "sku": "price-multi-small",
                    "price": Decimal("9.00"),
                    "stock": 1,
                },
                {
                    "name": "Large",
                    "sku": "price-multi-large",
                    "price": Decimal("12.00"),
                    "stock": 1,
                },
            ],
            price="9.00",
            name="Multi Musk",
        )
        self.multi_variants = list(self.multi.variants.order_by("id"))
        self.client.force_authenticate(self.catmgr)

    def _legacy_price(self):
        return self.legacy.variants.get().price

    def _post(self, items, client=None):
        client = client or self.client
        return client.post(self.URL, {"items": items}, format="json")

    def test_batch_updates_legacy_and_sole_variant_rows_with_exact_response(self):
        res = self._post(
            [
                {"product_id": self.legacy.id, "price": "12.34"},
                {"product_id": self.sole.id, "price": "7.50"},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            res.data,
            {
                "updated": [
                    {"product_id": self.legacy.id, "price": "12.34"},
                    {"product_id": self.sole.id, "price": "7.50"},
                ]
            },
        )
        self.assertEqual(self._legacy_price(), Decimal("12.34"))
        self.assertEqual(self.legacy.variants.count(), 1)
        self.sole.refresh_from_db()
        self.assertEqual(self.sole.price, Decimal("5.00"))
        self.assertEqual(self.sole.variant_min_price, Decimal("7.50"))
        self.sole_variant.refresh_from_db()
        self.assertEqual(self.sole_variant.price, Decimal("7.50"))
        self.assertFalse(self.sole.variants.get(name="Retired").is_active)
        self.assertEqual(StockMovement.objects.count(), 0)
        self.assertEqual(LogEntry.objects.count(), 2)

    def test_negative_price_item_rejected_with_no_changes_and_zero_allowed(self):
        res = self._post(
            [
                {"product_id": self.legacy.id, "price": "12.34"},
                {"product_id": self.sole.id, "price": "-1.00"},
            ]
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data["error"],
            "items[1].price: Ensure this value is greater than or equal to 0.",
        )
        self.sole_variant.refresh_from_db()
        self.assertEqual(self._legacy_price(), Decimal("10.00"))
        self.assertEqual(self.sole_variant.price, Decimal("5.00"))
        self.assertEqual(LogEntry.objects.count(), 0)

        res = self._post(
            [
                {"product_id": self.legacy.id, "price": "0"},
                {"product_id": self.sole.id, "price": "7.50"},
            ]
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.sole_variant.refresh_from_db()
        self.assertEqual(self._legacy_price(), Decimal("0.00"))
        self.assertEqual(self.sole_variant.price, Decimal("7.50"))

    def test_rejected_price_item_leaves_every_target_unchanged(self):
        res = self._post(
            [
                {"product_id": self.legacy.id, "price": "12.34"},
                {"product_id": self.sole.id, "price": "not-a-number"},
            ]
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data["error"], "items[1].price: A valid number is required."
        )
        self.assertEqual(self._legacy_price(), Decimal("10.00"))
        self.sole_variant.refresh_from_db()
        self.assertEqual(self.sole_variant.price, Decimal("5.00"))
        self.assertEqual(LogEntry.objects.count(), 0)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_direct_price_refused_for_multi_active_variant_product_rolls_back(self):
        res = self._post(
            [
                {"product_id": self.legacy.id, "price": "12.34"},
                {"product_id": self.multi.id, "price": "8.00"},
            ]
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data["error"],
            "items[1].price: Price can only be set directly when the product has "
            "exactly one active variant; set variant prices instead.",
        )
        self.assertEqual(self._legacy_price(), Decimal("10.00"))
        for variant in self.multi_variants:
            variant.refresh_from_db()
        self.assertEqual(
            [variant.price for variant in self.multi_variants],
            [Decimal("9.00"), Decimal("12.00")],
        )
        self.assertEqual(LogEntry.objects.count(), 0)

    def test_duplicate_and_unknown_targets_are_400_with_no_writes(self):
        cases = (
            (
                "duplicate",
                [
                    {"product_id": self.legacy.id, "price": "12.34"},
                    {"product_id": self.legacy.id, "price": "13.34"},
                ],
                "items[1].product_id duplicates an earlier item",
            ),
            (
                "unknown",
                [
                    {"product_id": self.legacy.id, "price": "12.34"},
                    {"product_id": 999999, "price": "1.00"},
                ],
                "Product not found: 999999",
            ),
        )
        for label, items, expected in cases:
            with self.subTest(label=label):
                res = self._post(items)
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["error"], expected)
        self.assertEqual(self._legacy_price(), Decimal("10.00"))
        self.assertEqual(LogEntry.objects.count(), 0)

    def test_oversized_batch_is_400_and_writes_nothing(self):
        items = [{"product_id": self.legacy.id, "price": "12.34"}] * 101
        res = self._post(items)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "items must contain at most 100 entries")
        self.assertEqual(self._legacy_price(), Decimal("10.00"))

    def test_batch_at_the_limit_is_accepted(self):
        products = [
            _variant_product(
                f"price-limit-{index}",
                [{"name": "D", "sku": f"limit-{index}", "price": Decimal("1.00")}],
                name=f"Limit {index}",
            )
            for index in range(100)
        ]
        items = [{"product_id": product.id, "price": "2.00"} for product in products]
        res = self._post(items)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(res.data["updated"]), 100)
        self.assertEqual(
            {row["product_id"] for row in res.data["updated"]},
            {product.id for product in products},
        )
        self.assertEqual(
            set(
                ProductVariant.objects.filter(product__in=products).values_list(
                    "price", flat=True
                )
            ),
            {Decimal("2.00")},
        )

    def test_malformed_payloads_are_400_never_500(self):
        cases = [
            ("array", [1, 2], "items must be a non-empty list"),
            ("missing", {}, "items must be a non-empty list"),
            ("not-list", {"items": "x"}, "items must be a non-empty list"),
            ("empty", {"items": []}, "items must be a non-empty list"),
            ("item-not-object", {"items": [1]}, "items[0] must be an object"),
            (
                "top-level-unexpected-field",
                {"items": [{"product_id": self.legacy.id, "price": "1.00"}], "x": 1},
                "body has unexpected fields: x",
            ),
            (
                "unexpected-field",
                {"items": [{"product_id": self.legacy.id, "price": "1.00", "x": 1}]},
                "items[0] has unexpected fields: x",
            ),
            (
                "product-id-bool",
                {"items": [{"product_id": True, "price": "1.00"}]},
                "items[0].product_id must be a positive integer",
            ),
            (
                "product-id-string",
                {"items": [{"product_id": "1", "price": "1.00"}]},
                "items[0].product_id must be a positive integer",
            ),
            (
                "product-id-zero",
                {"items": [{"product_id": 0, "price": "1.00"}]},
                "items[0].product_id must be a positive integer",
            ),
            (
                "price-missing",
                {"items": [{"product_id": self.legacy.id}]},
                "items[0].price is required",
            ),
            (
                "price-null",
                {"items": [{"product_id": self.legacy.id, "price": None}]},
                "items[0].price: This field may not be null.",
            ),
            (
                "price-too-many-decimals",
                {"items": [{"product_id": self.legacy.id, "price": "1.234"}]},
                "items[0].price: Ensure that there are no more than 2 decimal places.",
            ),
        ]
        for label, payload, expected in cases:
            with self.subTest(label=label):
                res = self.client.post(self.URL, payload, format="json")
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["error"], expected)
        self.legacy.refresh_from_db()
        self.assertEqual(self.legacy.price, Decimal("10.00"))
        self.assertEqual(LogEntry.objects.count(), 0)

    def test_non_object_body_is_400_like_empty_object(self):
        expected = self.client.post(self.URL, "{}", content_type="application/json")
        self.assertEqual(expected.status_code, 400, expected.data)
        self.assertEqual(expected.data["error"], "items must be a non-empty list")
        for body in RAW_BODIES:
            with self.subTest(body=body):
                res = self.client.post(self.URL, body, content_type="application/json")
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.content, expected.content)
                self.assertEqual(res.data, expected.data)

    def test_capability_boundaries(self):
        payload = [{"product_id": self.legacy.id, "price": "12.34"}]
        anonymous = self.fresh_client().post(
            self.URL, {"items": payload}, format="json"
        )
        self.assertEqual(anonymous.status_code, 403)
        self.assertEqual(anonymous.data["code"], "permission_denied")
        plain = self.make_user("bulk-price-plain")
        client = self.fresh_client()
        client.force_authenticate(plain)
        self.assertEqual(
            client.post(self.URL, {"items": payload}, format="json").status_code, 403
        )
        client.force_authenticate(self.invmgr)
        denied = client.post(self.URL, {"items": payload}, format="json")
        self.assertEqual(denied.status_code, 403, denied.data)
        self.assertEqual(
            denied.data["error"],
            "You do not have permission to perform this action.",
        )
        self.legacy.refresh_from_db()
        self.assertEqual(self.legacy.price, Decimal("10.00"))
        for user in (self.catmgr, self.admin_user):
            with self.subTest(user=user.username):
                client.force_authenticate(user)
                res = client.post(self.URL, {"items": payload}, format="json")
                self.assertEqual(res.status_code, 200, res.data)

    def test_mid_request_failure_rolls_back_earlier_product_update(self):
        original = products_views.log_api_mutations
        events_before = AuditEvent.objects.count()

        def fail_after_writes(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("mid-batch failure")

        self.client.raise_request_exception = False
        try:
            with mock.patch.object(
                products_views, "log_api_mutations", side_effect=fail_after_writes
            ):
                res = self._post(
                    [
                        {"product_id": self.legacy.id, "price": "12.34"},
                        {"product_id": self.sole.id, "price": "7.50"},
                    ]
                )
        finally:
            self.client.raise_request_exception = True
        self.assertEqual(res.status_code, 500)
        self.legacy.refresh_from_db()
        self.sole_variant.refresh_from_db()
        self.assertEqual(self.legacy.price, Decimal("10.00"))
        self.assertEqual(self.sole_variant.price, Decimal("5.00"))
        self.assertEqual(LogEntry.objects.count(), 0)
        self.assertEqual(AuditEvent.objects.count(), events_before)
        self.assertEqual(StockMovement.objects.count(), 0)


@tag("products")
class BulkStockApiTests(ApiTestCase):
    URL = BULK_STOCK_URL

    def setUp(self):
        self.catmgr = _role_user(ROLE_CATALOGUE, "bulk-stock-cat")
        self.invmgr = _role_user(ROLE_INVENTORY, "bulk-stock-inv")
        self.admin_user = _role_user(ROLE_ADMIN, "bulk-stock-admin")
        self.legacy = _bare_product("stock-legacy", stock=10, name="Stock Legacy")
        self.sole = _variant_product(
            "stock-sole",
            [
                {
                    "name": "Only",
                    "sku": "stock-sole-only",
                    "price": Decimal("5.00"),
                    "stock": 5,
                }
            ],
            name="Stock Sole",
        )
        self.sole_variant = self.sole.variants.get(name="Only")
        self.multi = _variant_product(
            "stock-multi",
            [
                {
                    "name": "Small",
                    "sku": "stock-multi-small",
                    "price": Decimal("9.00"),
                    "stock": 4,
                },
                {
                    "name": "Large",
                    "sku": "stock-multi-large",
                    "price": Decimal("12.00"),
                    "stock": 6,
                },
            ],
            name="Stock Multi",
        )
        self.multi_variants = list(self.multi.variants.order_by("id"))
        self.multi_v1, self.multi_v2 = self.multi_variants
        self.client.force_authenticate(self.invmgr)

    def _post(self, items, client=None):
        client = client or self.client
        return client.post(self.URL, {"items": items}, format="json")

    def _assert_stock_state(
        self,
        *,
        legacy=10,
        sole=5,
        multi_v1=4,
        multi_v2=6,
        movements=0,
    ):
        self.legacy.refresh_from_db()
        self.sole_variant.refresh_from_db()
        self.multi_v1.refresh_from_db()
        self.multi_v2.refresh_from_db()
        self.assertEqual(self.legacy.stock, legacy)
        self.assertEqual(self.sole_variant.stock, sole)
        self.assertEqual(self.sole.stock, 0)
        self.assertEqual(self.multi_v1.stock, multi_v1)
        self.assertEqual(self.multi_v2.stock, multi_v2)
        self.assertEqual(self.multi.stock, 0)
        self.assertEqual(StockMovement.objects.count(), movements)

    def test_mixed_batch_ledgers_exact_rows_and_returns_exact_response(self):
        res = self._post(
            [
                {
                    "product_id": self.legacy.id,
                    "delta": 5,
                    "reason": "restock",
                    "note": "batch top-up",
                },
                {
                    "product_id": self.sole.id,
                    "delta": -2,
                    "reason": "damage",
                },
                {
                    "product_id": self.multi.id,
                    "variant_id": self.multi_v2.id,
                    "delta": -1,
                    "reason": "correction",
                    "note": "shrink",
                },
            ]
        )
        self.assertEqual(res.status_code, 201, res.data)
        rows = res.data["adjusted"]
        self.assertEqual(len(rows), 3)
        expected = [
            (self.legacy.id, None, 5, 15, "restock", "batch top-up"),
            (self.sole.id, self.sole_variant.id, -2, 3, "damage", ""),
            (self.multi.id, self.multi_v2.id, -1, 5, "correction", "shrink"),
        ]
        for row, (product_id, variant_id, delta, stock_after, reason, note) in zip(
            rows, expected, strict=True
        ):
            with self.subTest(product_id=product_id):
                self.assertEqual(
                    {key: row[key] for key in row if key != "movement_id"},
                    {
                        "product_id": product_id,
                        "variant_id": variant_id,
                        "delta": delta,
                        "stock_after": stock_after,
                        "reason": reason,
                        "note": note,
                    },
                )
                movement = StockMovement.objects.get(pk=row["movement_id"])
                self.assertEqual(movement.product_id, product_id)
                self.assertEqual(movement.variant_id, variant_id)
                self.assertEqual(movement.delta, delta)
                self.assertEqual(movement.stock_after, stock_after)
                self.assertEqual(movement.reason, reason)
                self.assertEqual(movement.note, note)
                self.assertEqual(movement.created_by_id, self.invmgr.id)
        self.assertEqual(len({row["movement_id"] for row in rows}), 3)
        self._assert_stock_state(legacy=15, sole=3, multi_v1=4, multi_v2=5, movements=3)

    def test_below_zero_later_item_rolls_back_earlier_adjustment(self):
        res = self._post(
            [
                {
                    "product_id": self.legacy.id,
                    "delta": 5,
                    "reason": "restock",
                },
                {
                    "product_id": self.sole.id,
                    "delta": -99,
                    "reason": "damage",
                },
            ]
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "items[1]: stock adjustment refused")
        self._assert_stock_state()

    def test_ambiguous_multi_variant_without_variant_id_is_400(self):
        res = self._post(
            [{"product_id": self.multi.id, "delta": 1, "reason": "restock"}]
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data["error"],
            "items[0]: adjustment requires an explicit variant",
        )
        self._assert_stock_state()

    def test_ambiguous_later_item_rolls_back_earlier_adjustment(self):
        res = self._post(
            [
                {"product_id": self.legacy.id, "delta": 5, "reason": "restock"},
                {"product_id": self.multi.id, "delta": 1, "reason": "restock"},
            ]
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data["error"],
            "items[1]: adjustment requires an explicit variant",
        )
        self._assert_stock_state()

    def test_foreign_or_unknown_variant_targets_are_400(self):
        cases = (
            (
                "foreign",
                [
                    {
                        "product_id": self.sole.id,
                        "variant_id": self.multi_v1.id,
                        "delta": 1,
                        "reason": "restock",
                    }
                ],
                "items[0]: Variant not found",
            ),
            (
                "unknown",
                [
                    {
                        "product_id": self.multi.id,
                        "variant_id": 999999,
                        "delta": 1,
                        "reason": "restock",
                    }
                ],
                "items[0]: Variant not found",
            ),
        )
        for label, items, expected in cases:
            with self.subTest(label=label):
                res = self._post(items)
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["error"], expected)
        self._assert_stock_state()

    def test_unknown_product_target_is_400_with_no_writes(self):
        res = self._post(
            [
                {
                    "product_id": self.legacy.id,
                    "delta": 5,
                    "reason": "restock",
                },
                {
                    "product_id": 999999,
                    "delta": 1,
                    "reason": "restock",
                },
            ]
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Product not found: 999999")
        self._assert_stock_state()

    def test_duplicate_targets_are_400_with_no_writes(self):
        cases = (
            (
                "legacy-duplicate",
                [
                    {
                        "product_id": self.legacy.id,
                        "delta": 1,
                        "reason": "restock",
                    },
                    {
                        "product_id": self.legacy.id,
                        "delta": 2,
                        "reason": "restock",
                    },
                ],
            ),
            (
                "sole-implicit-duplicate",
                [
                    {
                        "product_id": self.sole.id,
                        "delta": 1,
                        "reason": "restock",
                    },
                    {
                        "product_id": self.sole.id,
                        "delta": 2,
                        "reason": "restock",
                    },
                ],
            ),
            (
                "sole-implicit-and-explicit-duplicate",
                [
                    {
                        "product_id": self.sole.id,
                        "delta": 1,
                        "reason": "restock",
                    },
                    {
                        "product_id": self.sole.id,
                        "variant_id": self.sole_variant.id,
                        "delta": 2,
                        "reason": "restock",
                    },
                ],
            ),
            (
                "multi-same-variant-duplicate",
                [
                    {
                        "product_id": self.multi.id,
                        "variant_id": self.multi_v1.id,
                        "delta": 1,
                        "reason": "restock",
                    },
                    {
                        "product_id": self.multi.id,
                        "variant_id": self.multi_v1.id,
                        "delta": 2,
                        "reason": "restock",
                    },
                ],
            ),
        )
        for label, items in cases:
            with self.subTest(label=label):
                res = self._post(items)
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(
                    res.data["error"], "items[1] duplicates an earlier target"
                )
        self._assert_stock_state()

    def test_two_distinct_variants_of_one_product_are_allowed(self):
        res = self._post(
            [
                {
                    "product_id": self.multi.id,
                    "variant_id": self.multi_v1.id,
                    "delta": 2,
                    "reason": "restock",
                },
                {
                    "product_id": self.multi.id,
                    "variant_id": self.multi_v2.id,
                    "delta": -1,
                    "reason": "damage",
                },
            ]
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(res.data["adjusted"]), 2)
        self._assert_stock_state(multi_v1=6, multi_v2=5, movements=2)

    def test_oversized_batch_is_400_and_writes_nothing(self):
        items = [
            {
                "product_id": self.legacy.id,
                "delta": 1,
                "reason": "restock",
            }
        ] * 101
        res = self._post(items)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "items must contain at most 100 entries")
        self._assert_stock_state()

    def test_batch_at_the_limit_is_accepted(self):
        products = [
            _bare_product(
                f"stock-limit-{index}",
                stock=1,
                name=f"Stock Limit {index}",
            )
            for index in range(100)
        ]
        items = [
            {"product_id": product.id, "delta": 1, "reason": "restock"}
            for product in products
        ]
        res = self._post(items)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(res.data["adjusted"]), 100)
        self.assertEqual(
            set(
                Product.objects.filter(pk__in=[p.pk for p in products]).values_list(
                    "stock", flat=True
                )
            ),
            {2},
        )
        self.assertEqual(StockMovement.objects.count(), 100)

    @skipUnless(connection.vendor == "postgresql", "SQLite columns are 64-bit")
    def test_oversized_delta_is_400_not_500(self):
        for delta in (3_000_000_000, 2_147_483_648, -2_147_483_649):
            with self.subTest(delta=delta):
                bulk = self._post(
                    [
                        {
                            "product_id": self.legacy.id,
                            "delta": delta,
                            "reason": "correction",
                        }
                    ]
                )
                self.assertEqual(bulk.status_code, 400, bulk.data)
                self.assertEqual(
                    bulk.data["error"], "items[0]: stock adjustment refused"
                )
                single = self.client.post(
                    SINGLE_ADJUST_URL,
                    {
                        "product_id": self.legacy.id,
                        "delta": delta,
                        "reason": "correction",
                    },
                    format="json",
                )
                self.assertEqual(single.status_code, 400, single.data)
                self.assertIn("ledger range", single.data["error"])
        self._assert_stock_state()

    def test_ledger_range_boundaries_are_accepted(self):
        upper = 2_147_483_647
        bulk = self._post(
            [
                {
                    "product_id": self.legacy.id,
                    "delta": upper,
                    "reason": "correction",
                }
            ]
        )
        self.assertEqual(bulk.status_code, 201, bulk.data)
        self.assertEqual(bulk.data["adjusted"][0]["stock_after"], 10 + upper)
        self.assertEqual(StockMovement.objects.get().delta, upper)
        lower = -2_147_483_648
        single = self.client.post(
            SINGLE_ADJUST_URL,
            {
                "product_id": self.legacy.id,
                "delta": lower,
                "reason": "correction",
            },
            format="json",
        )
        self.assertEqual(single.status_code, 201, single.data)
        self.assertEqual(single.data["stock_after"], 10 + upper + lower)
        self.assertEqual(
            StockMovement.objects.order_by("id").last().delta,
            lower,
        )

    def test_stock_overflow_is_400_not_500(self):
        stock_max = 9223372036854775807
        Product.objects.filter(pk=self.legacy.pk).update(stock=stock_max)
        ProductVariant.objects.filter(pk=self.sole_variant.pk).update(stock=stock_max)
        for product_id in (self.legacy.id, self.sole.id):
            with self.subTest(product_id=product_id):
                bulk = self._post(
                    [
                        {
                            "product_id": product_id,
                            "delta": 1,
                            "reason": "restock",
                        }
                    ]
                )
                self.assertEqual(bulk.status_code, 400, bulk.data)
                self.assertEqual(
                    bulk.data["error"], "items[0]: stock adjustment refused"
                )
                single = self.client.post(
                    SINGLE_ADJUST_URL,
                    {
                        "product_id": product_id,
                        "delta": 1,
                        "reason": "restock",
                    },
                    format="json",
                )
                self.assertEqual(single.status_code, 400, single.data)
                self.assertIn("stock maximum", single.data["error"])
        self.legacy.refresh_from_db()
        self.sole_variant.refresh_from_db()
        self.assertEqual(self.legacy.stock, stock_max)
        self.assertEqual(self.sole_variant.stock, stock_max)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_malformed_payloads_are_400_never_500(self):
        base_item = {
            "product_id": self.legacy.id,
            "delta": 1,
            "reason": "restock",
        }
        cases = [
            ("array", [1, 2], "items must be a non-empty list"),
            ("missing", {}, "items must be a non-empty list"),
            ("not-list", {"items": "x"}, "items must be a non-empty list"),
            ("empty", {"items": []}, "items must be a non-empty list"),
            ("item-not-object", {"items": [1]}, "items[0] must be an object"),
            (
                "top-level-unexpected-field",
                {"items": [base_item], "extra": 1},
                "body has unexpected fields: extra",
            ),
            (
                "unexpected-field",
                {"items": [{**base_item, "extra": 1}]},
                "items[0] has unexpected fields: extra",
            ),
            (
                "product-id-missing",
                {"items": [{"delta": 1, "reason": "restock"}]},
                "items[0].product_id must be a positive integer",
            ),
            (
                "product-id-zero",
                {"items": [{**base_item, "product_id": 0}]},
                "items[0].product_id must be a positive integer",
            ),
            (
                "product-id-bool",
                {"items": [{**base_item, "product_id": True}]},
                "items[0].product_id must be a positive integer",
            ),
            (
                "product-id-string",
                {"items": [{**base_item, "product_id": "1"}]},
                "items[0].product_id must be a positive integer",
            ),
            (
                "variant-id-zero",
                {"items": [{**base_item, "variant_id": 0}]},
                "items[0].variant_id must be a positive integer or null",
            ),
            (
                "variant-id-bool",
                {"items": [{**base_item, "variant_id": True}]},
                "items[0].variant_id must be a positive integer or null",
            ),
            (
                "delta-missing",
                {"items": [{"product_id": self.legacy.id, "reason": "restock"}]},
                "items[0].delta is required",
            ),
            (
                "delta-bool",
                {"items": [{**base_item, "delta": True}]},
                "items[0].delta must be an integer",
            ),
            (
                "delta-string",
                {"items": [{**base_item, "delta": "2"}]},
                "items[0].delta must be an integer",
            ),
            (
                "delta-float",
                {"items": [{**base_item, "delta": 1.5}]},
                "items[0].delta must be an integer",
            ),
            (
                "reason-missing",
                {"items": [{"product_id": self.legacy.id, "delta": 1}]},
                "items[0].reason is required",
            ),
            (
                "reason-invalid",
                {"items": [{**base_item, "reason": "smuggled"}]},
                "items[0].reason must be one of: sale, restock, correction, "
                "damage, returned, other",
            ),
            (
                "reason-non-string",
                {"items": [{**base_item, "reason": ["restock"]}]},
                "items[0].reason must be one of: sale, restock, correction, "
                "damage, returned, other",
            ),
            (
                "note-non-string",
                {"items": [{**base_item, "note": 5}]},
                "items[0].note must be a string",
            ),
            (
                "note-too-long",
                {"items": [{**base_item, "note": "x" * 201}]},
                "items[0].note must be at most 200 characters",
            ),
        ]
        for label, payload, expected in cases:
            with self.subTest(label=label):
                res = self.client.post(self.URL, payload, format="json")
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.data["error"], expected)
        self._assert_stock_state()

    def test_non_object_body_is_400_like_empty_object(self):
        expected = self.client.post(self.URL, "{}", content_type="application/json")
        self.assertEqual(expected.status_code, 400, expected.data)
        self.assertEqual(expected.data["error"], "items must be a non-empty list")
        for body in RAW_BODIES:
            with self.subTest(body=body):
                res = self.client.post(self.URL, body, content_type="application/json")
                self.assertEqual(res.status_code, 400, res.data)
                self.assertEqual(res.content, expected.content)
                self.assertEqual(res.data, expected.data)
        self._assert_stock_state()

    def test_capability_boundaries(self):
        payload = [{"product_id": self.legacy.id, "delta": 1, "reason": "restock"}]
        anonymous = self.fresh_client().post(
            self.URL, {"items": payload}, format="json"
        )
        self.assertEqual(anonymous.status_code, 403)
        self.assertEqual(anonymous.data["code"], "permission_denied")
        plain = self.make_user("bulk-stock-plain")
        client = self.fresh_client()
        client.force_authenticate(plain)
        self.assertEqual(
            client.post(self.URL, {"items": payload}, format="json").status_code, 403
        )
        client.force_authenticate(self.catmgr)
        denied = client.post(self.URL, {"items": payload}, format="json")
        self.assertEqual(denied.status_code, 403, denied.data)
        self.assertEqual(
            denied.data["error"],
            "You do not have permission to perform this action.",
        )
        self._assert_stock_state()
        for user in (self.invmgr, self.admin_user):
            with self.subTest(user=user.username):
                client.force_authenticate(user)
                res = client.post(self.URL, {"items": payload}, format="json")
                self.assertEqual(res.status_code, 201, res.data)

    def test_mid_request_failure_rolls_back_earlier_adjustment(self):
        # Fails after the stock rows are written, before their ledger rows.
        failure = RuntimeError("mid-batch failure")
        self.client.raise_request_exception = False
        try:
            with mock.patch.object(
                StockMovement.objects, "bulk_create", side_effect=failure
            ):
                res = self._post(
                    [
                        {
                            "product_id": self.legacy.id,
                            "delta": 5,
                            "reason": "restock",
                        },
                        {
                            "product_id": self.sole.id,
                            "delta": -2,
                            "reason": "damage",
                        },
                    ]
                )
        finally:
            self.client.raise_request_exception = True
        self.assertEqual(res.status_code, 500)
        self._assert_stock_state()


@tag("products")
class BulkLockOrderShapeTests(ApiTestCase):
    """Single-thread SQL pins: advisory lock before product -> variant ascending."""

    def setUp(self):
        self.invmgr = _role_user(ROLE_INVENTORY, "lock-shape-inv")
        self.catmgr = _role_user(ROLE_CATALOGUE, "lock-shape-cat")
        self.product = _variant_product(
            "lock-shape-product",
            [
                {
                    "name": "Small",
                    "sku": "lock-small",
                    "price": Decimal("5.00"),
                    "stock": 3,
                },
                {
                    "name": "Large",
                    "sku": "lock-large",
                    "price": Decimal("6.00"),
                    "stock": 4,
                },
            ],
            name="Lock Shape Product",
        )

    def _assert_lock_order(self, statements):
        advisory = [
            index
            for index, sql in enumerate(statements)
            if "pg_advisory_xact_lock" in sql
        ]
        product_locks = [
            index
            for index, sql in enumerate(statements)
            if "products_products" in sql
            and ("FOR NO KEY UPDATE" in sql or "FOR UPDATE" in sql)
        ]
        variant_locks = [
            index
            for index, sql in enumerate(statements)
            if "products_productvariant" in sql
            and ("FOR NO KEY UPDATE" in sql or "FOR UPDATE" in sql)
        ]
        self.assertTrue(advisory, "no catalogue advisory lock taken")
        self.assertTrue(product_locks, "no product row lock taken")
        self.assertTrue(variant_locks, "no variant row lock taken")
        for index in product_locks + variant_locks:
            self.assertIn("FOR NO KEY UPDATE", statements[index])
            self.assertNotIn("FOR UPDATE", statements[index])
        self.assertLess(min(advisory), min(product_locks))
        # The first product lock is the ascending pre-lock; later product locks
        # inside adjust_stock are already-held row re-locks.
        self.assertLess(min(product_locks), min(variant_locks))
        self.assertIn(
            'ORDER BY "products_products"."id" ASC',
            statements[min(product_locks)],
        )
        for index in product_locks:
            if "ORDER BY" in statements[index]:
                self.assertIn(
                    'ORDER BY "products_products"."id" ASC',
                    statements[index],
                )
        for index in variant_locks:
            self.assertIn(
                'ORDER BY "products_productvariant"."id" ASC',
                statements[index],
            )

    def test_bulk_price_takes_advisory_lock_before_product_locks(self):
        if connection.vendor != "postgresql":
            self.skipTest("the catalogue advisory lock is PostgreSQL-only")
        price_product = _variant_product(
            "lock-shape-price",
            [
                {
                    "name": "Only",
                    "sku": "lock-price-only",
                    "price": Decimal("5.00"),
                    "stock": 3,
                }
            ],
            name="Lock Shape Price",
        )
        self.client.force_authenticate(self.catmgr)
        with CaptureQueriesContext(connection) as captured:
            res = self.client.post(
                BULK_PRICE_URL,
                {"items": [{"product_id": price_product.id, "price": "8.00"}]},
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.data)
        statements = [query["sql"] for query in captured.captured_queries]
        advisory = [
            index
            for index, sql in enumerate(statements)
            if "pg_advisory_xact_lock" in sql
        ]
        product_locks = [
            index
            for index, sql in enumerate(statements)
            if "products_products" in sql
            and ("FOR NO KEY UPDATE" in sql or "FOR UPDATE" in sql)
        ]
        variant_locks = [
            index
            for index, sql in enumerate(statements)
            if "products_productvariant" in sql
            and ("FOR NO KEY UPDATE" in sql or "FOR UPDATE" in sql)
        ]
        self.assertTrue(advisory, "no catalogue advisory lock taken")
        self.assertTrue(product_locks, "no product row lock taken")
        self.assertTrue(variant_locks, "no variant row lock taken")
        for index in product_locks + variant_locks:
            self.assertIn("FOR NO KEY UPDATE", statements[index])
            self.assertNotIn("FOR UPDATE", statements[index])
        self.assertLess(min(advisory), min(product_locks))
        self.assertLess(min(product_locks), min(variant_locks))
        self.assertIn(
            'ORDER BY "products_products"."id" ASC',
            "\n".join(statements[index] for index in product_locks),
        )
        for index in variant_locks:
            self.assertIn(
                'ORDER BY "products_productvariant"."id" ASC',
                statements[index],
            )

    def test_bulk_stock_takes_advisory_then_products_then_variants_ascending(self):
        if connection.vendor != "postgresql":
            self.skipTest("the catalogue advisory lock is PostgreSQL-only")
        self.client.force_authenticate(self.invmgr)
        variant = self.product.variants.order_by("id").first()
        with CaptureQueriesContext(connection) as captured:
            res = self.client.post(
                BULK_STOCK_URL,
                {
                    "items": [
                        {
                            "product_id": self.product.id,
                            "variant_id": variant.id,
                            "delta": 1,
                            "reason": "restock",
                        }
                    ]
                },
                format="json",
            )
        self.assertEqual(res.status_code, 201, res.data)
        statements = [query["sql"] for query in captured.captured_queries]
        self._assert_lock_order(statements)

    def test_admin_bulk_adjust_takes_advisory_then_products_then_variants(self):
        if connection.vendor != "postgresql":
            self.skipTest("the catalogue advisory lock is PostgreSQL-only")
        User.objects.create_superuser(
            "lock-admin", "lock-admin@example.com", TEST_PASSWORD
        )
        self.assertTrue(
            self.client.login(username="lock-admin", password=TEST_PASSWORD)
        )
        with CaptureQueriesContext(connection) as captured:
            res = self.client.post(
                ADMIN_PRODUCT_URL,
                {
                    "action": "adjust_stock",
                    "_selected_action": [str(self.product.id)],
                    "select_across": "0",
                    "apply": "1",
                    "delta": "1",
                    "reason": "restock",
                    "note": "lock shape",
                },
                follow=True,
            )
        self.assertEqual(res.status_code, 200)
        statements = [query["sql"] for query in captured.captured_queries]
        self._assert_lock_order(statements)


@tag("products")
@tag("e2e")
@override_settings(ADMISSION_ENABLED=False)
class BulkAdminConcurrencyTests(TransactionTestCase):
    """Real PostgreSQL threads/barriers: bulk paths serialize without deadlock."""

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("row locks and advisory locks require PostgreSQL")
        self.invmgr = _role_user(ROLE_INVENTORY, "conc-inv")
        self.catmgr = _role_user(ROLE_CATALOGUE, "conc-cat")
        User.objects.create_superuser(
            "conc-admin", "conc-admin@example.com", TEST_PASSWORD
        )

    def _threads(self, targets):
        barrier = threading.Barrier(len(targets))
        outcomes = {}

        def run(name, callable_):
            close_old_connections()
            try:
                barrier.wait(timeout=30)
                outcomes[name] = callable_()
            except Exception as exc:  # surfaced by the assertion below
                outcomes[name] = exc
            finally:
                connection.close()

        threads = [
            threading.Thread(target=run, args=(name, callable_))
            for name, callable_ in targets
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        for name, outcome in outcomes.items():
            if isinstance(outcome, Exception):
                self.fail(f"{name} raised {outcome!r}")
        return outcomes

    def _api_post_body(self, user_id, url, body):
        user = User.objects.get(pk=user_id)
        client = APIClient()
        client.force_authenticate(user=user)
        return client.post(url, body, format="json")

    def _api_post(self, user_id, url, items):
        return self._api_post_body(user_id, url, {"items": items})

    def _admin_batch(self, first, second):
        client = APIClient()
        self.assertTrue(client.login(username="conc-admin", password=TEST_PASSWORD))
        return client.post(
            ADMIN_PRODUCT_URL,
            {
                "action": "adjust_stock",
                "_selected_action": [str(first.pk), str(second.pk)],
                "select_across": "0",
                "apply": "1",
                "delta": "5",
                "reason": "restock",
                "note": "conc",
            },
            follow=True,
        )

    def _wait_until_row_locked(self, row):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                with transaction.atomic():
                    type(row).objects.select_for_update(nowait=True).get(pk=row.pk)
            except OperationalError:
                return
            time.sleep(0.01)
        self.fail(f"{type(row).__name__} {row.pk} was never locked by the batch")

    def _wait_for_blocked_product_locks(self, count):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM pg_locks "
                    "WHERE NOT granted AND locktype = 'transactionid'"
                )
                if cursor.fetchone()[0] >= count:
                    return
            time.sleep(0.01)
        self.fail(f"fewer than {count} writers blocked on product rows")

    @staticmethod
    def _long_lock_timeout():
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '10s'")

    def _wait_for_blocked_advisory(self):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) FROM pg_locks "
                    "WHERE NOT granted AND locktype = 'advisory'"
                )
                if cursor.fetchone()[0] >= 1:
                    return
            time.sleep(0.01)
        self.fail("no writer blocked on the catalogue advisory lock")

    def _run_while_batch_blocked(self, start_batch, while_locked, variants=False):
        """Run a batch that locks `first` then blocks on `second`'s row lock.

        The returned ``while_locked(first, second)`` runs while the batch
        transaction is open and holding the product row locks. With
        ``variants`` the batch blocks on `second`'s variant row instead, so it
        also holds both products and `first`'s variant.
        """
        first = _bare_product("conc-first", stock=10, name="Conc First")
        second = _bare_product("conc-second", stock=10, name="Conc Second")
        self.assertLess(first.pk, second.pk)
        held, contended = first, second
        if variants:
            held, contended = (
                ProductVariant.objects.create(
                    product=product, name="One", price=Decimal("10.00"), stock=10
                )
                for product in (first, second)
            )
            self.assertLess(held.pk, contended.pk)
        q_locked = threading.Event()
        release_q = threading.Event()
        blocker_errors = {}
        batch_outcome = {}

        def hold_second():
            close_old_connections()
            try:
                with transaction.atomic():
                    type(contended).objects.select_for_update().get(pk=contended.pk)
                    q_locked.set()
                    release_q.wait(timeout=30)
            except Exception as exc:  # pragma: no cover - surfaced below
                blocker_errors["error"] = exc
            finally:
                connection.close()

        def run_batch():
            close_old_connections()
            try:
                self._long_lock_timeout()
                batch_outcome["response"] = start_batch(first, second)
            except Exception as exc:  # pragma: no cover - surfaced below
                batch_outcome["error"] = exc
            finally:
                connection.close()

        blocker = threading.Thread(target=hold_second)
        blocker.start()
        try:
            self.assertTrue(q_locked.wait(timeout=30), "blocker never locked second")
            batch_thread = threading.Thread(target=run_batch)
            batch_thread.start()
            try:
                self._wait_until_row_locked(held)
                result = while_locked(first, second)
            finally:
                release_q.set()
                batch_thread.join(timeout=30)
                blocker.join(timeout=30)
        finally:
            release_q.set()
            blocker.join(timeout=30)
        self.assertFalse(batch_thread.is_alive(), "batch request hung")
        self.assertFalse(blocker.is_alive(), "blocker thread hung")
        self.assertEqual(blocker_errors, {})
        self.assertNotIn("error", batch_outcome, batch_outcome.get("error"))
        return first, second, result, batch_outcome["response"]

    def _fk_insert_against(self, first, _second):
        buyer = User.objects.create_user(
            "conc-fk-buyer", "conc-fk-buyer@example.com", TEST_PASSWORD
        )
        order = Order.objects.create(
            user=buyer,
            full_name="Conc FK Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("20.00"),
        )
        outcome = {}
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '1000ms'")
                StockReservation.objects.create(
                    product=first,
                    variant=first.variants.first(),
                    order=order,
                    quantity=1,
                    expires_at=timezone.now() + timedelta(minutes=5),
                )
        except Exception as exc:
            outcome["error"] = exc
        return outcome

    def test_two_bulk_stock_batches_in_opposite_order_do_not_deadlock(self):
        first = _bare_product("conc-stock-a", stock=10, name="Conc A")
        second = _bare_product("conc-stock-b", stock=10, name="Conc B")
        outcomes = self._threads(
            [
                (
                    "one",
                    lambda: self._api_post(
                        self.invmgr.id,
                        BULK_STOCK_URL,
                        [
                            {
                                "product_id": first.id,
                                "delta": 5,
                                "reason": "restock",
                            },
                            {
                                "product_id": second.id,
                                "delta": 3,
                                "reason": "restock",
                            },
                        ],
                    ),
                ),
                (
                    "two",
                    lambda: self._api_post(
                        self.invmgr.id,
                        BULK_STOCK_URL,
                        [
                            {
                                "product_id": second.id,
                                "delta": -4,
                                "reason": "damage",
                            },
                            {
                                "product_id": first.id,
                                "delta": -2,
                                "reason": "damage",
                            },
                        ],
                    ),
                ),
            ]
        )
        self.assertEqual(
            [outcome.status_code for outcome in outcomes.values()], [201, 201]
        )
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.stock, 13)
        self.assertEqual(second.stock, 9)
        movements = list(StockMovement.objects.order_by("id"))
        self.assertEqual(len(movements), 4)
        self.assertEqual(
            sorted(movement.delta for movement in movements), [-4, -2, 3, 5]
        )
        latest = {}
        for movement in movements:
            latest[movement.product_id] = movement.stock_after
        self.assertEqual(latest, {first.id: 13, second.id: 9})

    def test_bulk_stock_races_single_adjustment_without_deadlock(self):
        first = _bare_product("conc-single-a", stock=10, name="Single A")
        second = _bare_product("conc-single-b", stock=10, name="Single B")
        outcomes = self._threads(
            [
                (
                    "bulk",
                    lambda: self._api_post(
                        self.invmgr.id,
                        BULK_STOCK_URL,
                        [
                            {
                                "product_id": first.id,
                                "delta": 3,
                                "reason": "restock",
                            },
                            {
                                "product_id": second.id,
                                "delta": -2,
                                "reason": "damage",
                            },
                        ],
                    ),
                ),
                (
                    "single",
                    lambda: self._api_post_body(
                        self.invmgr.id,
                        SINGLE_ADJUST_URL,
                        {
                            "product_id": second.id,
                            "delta": -4,
                            "reason": "damage",
                        },
                    ),
                ),
            ]
        )
        self.assertIn(outcomes["bulk"].status_code, (201,))
        self.assertEqual(outcomes["single"].status_code, 201)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.stock, 13)
        self.assertEqual(second.stock, 4)
        self.assertEqual(StockMovement.objects.count(), 3)
        self.assertEqual(
            sorted(StockMovement.objects.values_list("delta", flat=True)),
            [-4, -2, 3],
        )

    def test_bulk_stock_races_sale_commit_with_exact_ledger_chain(self):
        product = _variant_product(
            "conc-sale",
            [
                {
                    "name": "Only",
                    "sku": "conc-sale-only",
                    "price": Decimal("10.00"),
                    "stock": 10,
                }
            ],
            name="Conc Sale",
        )
        variant = product.variants.get()
        buyer = User.objects.create_user(
            "conc-buyer", "conc-buyer@example.com", TEST_PASSWORD
        )
        order = Order.objects.create(
            user=buyer,
            full_name="Conc Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("20.00"),
        )
        OrderItem.objects.create(
            order=order,
            product=product,
            variant=variant,
            product_name=product.name,
            price=Decimal("10.00"),
            quantity=2,
            subtotal=Decimal("20.00"),
        )

        def sale():
            return commit_order_sale(Order.objects.get(pk=order.pk))

        outcomes = self._threads(
            [
                (
                    "bulk",
                    lambda: self._api_post(
                        self.invmgr.id,
                        BULK_STOCK_URL,
                        [
                            {
                                "product_id": product.id,
                                "delta": -3,
                                "reason": "damage",
                            }
                        ],
                    ),
                ),
                ("sale", sale),
            ]
        )
        self.assertEqual(outcomes["bulk"].status_code, 201)
        self.assertIsNone(outcomes["sale"])
        variant.refresh_from_db()
        self.assertEqual(variant.stock, 5)
        movements = list(StockMovement.objects.order_by("id"))
        self.assertEqual(len(movements), 2)
        self.assertEqual(sorted(row.delta for row in movements), [-3, -2])
        self.assertEqual(movements[0].stock_after, 10 + movements[0].delta)
        self.assertEqual(
            movements[1].stock_after,
            movements[0].stock_after + movements[1].delta,
        )
        self.assertEqual(movements[1].stock_after, 5)
        sale_row = StockMovement.objects.get(reason=StockMovement.Reason.SALE)
        self.assertEqual(sale_row.variant_id, variant.id)
        self.assertEqual(sale_row.delta, -2)
        adjust_row = StockMovement.objects.get(reason=StockMovement.Reason.DAMAGE)
        self.assertEqual(adjust_row.variant_id, variant.id)
        self.assertEqual(adjust_row.delta, -3)

    def test_bulk_price_races_bulk_stock_on_one_product(self):
        product = _variant_product(
            "conc-price-stock",
            [
                {
                    "name": "Only",
                    "sku": "conc-price-stock-only",
                    "price": Decimal("5.00"),
                    "stock": 5,
                }
            ],
            price="5.00",
            name="Conc Price Stock",
        )
        variant = product.variants.get()
        outcomes = self._threads(
            [
                (
                    "price",
                    lambda: self._api_post(
                        self.catmgr.id,
                        BULK_PRICE_URL,
                        [{"product_id": product.id, "price": "8.00"}],
                    ),
                ),
                (
                    "stock",
                    lambda: self._api_post(
                        self.invmgr.id,
                        BULK_STOCK_URL,
                        [
                            {
                                "product_id": product.id,
                                "delta": 2,
                                "reason": "restock",
                            }
                        ],
                    ),
                ),
            ]
        )
        self.assertEqual(outcomes["price"].status_code, 200)
        self.assertEqual(outcomes["stock"].status_code, 201)
        product.refresh_from_db()
        variant.refresh_from_db()
        self.assertEqual(product.variant_min_price, Decimal("8.00"))
        self.assertEqual(variant.price, Decimal("8.00"))
        self.assertEqual(variant.stock, 7)
        self.assertEqual(StockMovement.objects.count(), 1)
        movement = StockMovement.objects.get()
        self.assertEqual(movement.delta, 2)
        self.assertEqual(movement.stock_after, 7)

    def test_bulk_stock_key_share_commit_succeeds_while_batch_holds_rows(self):
        def start_batch(first, second):
            return self._api_post(
                self.invmgr.id,
                BULK_STOCK_URL,
                [
                    {"product_id": first.id, "delta": 5, "reason": "restock"},
                    {"product_id": second.id, "delta": 1, "reason": "restock"},
                ],
            )

        first, second, outcome, response = self._run_while_batch_blocked(
            start_batch, self._fk_insert_against
        )
        self.assertNotIn("error", outcome, outcome.get("error"))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(StockReservation.objects.filter(product=first).count(), 1)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.stock, 15)
        self.assertEqual(second.stock, 11)

    def test_bulk_price_key_share_commit_succeeds_while_batch_holds_rows(self):
        def start_batch(first, second):
            return self._api_post(
                self.catmgr.id,
                BULK_PRICE_URL,
                [
                    {"product_id": first.id, "price": "8.00"},
                    {"product_id": second.id, "price": "9.00"},
                ],
            )

        first, second, outcome, response = self._run_while_batch_blocked(
            start_batch, self._fk_insert_against, variants=True
        )
        self.assertNotIn("error", outcome, outcome.get("error"))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(StockReservation.objects.filter(product=first).count(), 1)
        self.assertEqual(first.variants.get().price, Decimal("8.00"))
        self.assertEqual(second.variants.get().price, Decimal("9.00"))

    def test_admin_bulk_adjust_key_share_commit_succeeds_while_batch_holds_rows(
        self,
    ):
        first, second, outcome, response = self._run_while_batch_blocked(
            self._admin_batch, self._fk_insert_against
        )
        self.assertNotIn("error", outcome, outcome.get("error"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StockReservation.objects.filter(product=first).count(), 1)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.stock, 15)
        self.assertEqual(second.stock, 15)

    def test_bulk_stock_excludes_concurrent_writer_without_lost_update(self):
        def start_batch(first, second):
            return self._api_post(
                self.invmgr.id,
                BULK_STOCK_URL,
                [
                    {"product_id": first.id, "delta": 5, "reason": "restock"},
                    {"product_id": second.id, "delta": 1, "reason": "restock"},
                ],
            )

        writer = {}

        def start_writer(first, second):
            def run_writer():
                close_old_connections()
                try:
                    self._long_lock_timeout()
                    writer["response"] = self._api_post_body(
                        self.invmgr.id,
                        SINGLE_ADJUST_URL,
                        {"product_id": first.pk, "delta": -4, "reason": "damage"},
                    )
                except Exception as exc:  # pragma: no cover - surfaced below
                    writer["error"] = exc
                finally:
                    connection.close()

            writer["thread"] = threading.Thread(target=run_writer)
            writer["thread"].start()
            self._wait_for_blocked_product_locks(2)

        first, second, _, response = self._run_while_batch_blocked(
            start_batch, start_writer
        )
        writer["thread"].join(timeout=30)
        self.assertFalse(writer["thread"].is_alive())
        self.assertNotIn("error", writer, writer.get("error"))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(writer["response"].status_code, 201, writer["response"].data)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.stock, 11)
        self.assertEqual(second.stock, 11)
        movements = list(StockMovement.objects.order_by("id"))
        self.assertEqual(sorted(movement.delta for movement in movements), [-4, 1, 5])
        product_moves = [
            movement for movement in movements if movement.product_id == first.pk
        ]
        self.assertEqual([movement.stock_after for movement in product_moves], [15, 11])

    def test_admin_bulk_adjust_excludes_concurrent_writer_without_lost_update(self):
        writer = {}

        def start_writer(first, second):
            def run_writer():
                close_old_connections()
                try:
                    self._long_lock_timeout()
                    writer["response"] = self._api_post_body(
                        self.invmgr.id,
                        SINGLE_ADJUST_URL,
                        {"product_id": first.pk, "delta": -4, "reason": "damage"},
                    )
                except Exception as exc:  # pragma: no cover - surfaced below
                    writer["error"] = exc
                finally:
                    connection.close()

            writer["thread"] = threading.Thread(target=run_writer)
            writer["thread"].start()
            self._wait_for_blocked_product_locks(2)

        first, second, _, response = self._run_while_batch_blocked(
            self._admin_batch, start_writer
        )
        writer["thread"].join(timeout=30)
        self.assertFalse(writer["thread"].is_alive())
        self.assertNotIn("error", writer, writer.get("error"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(writer["response"].status_code, 201, writer["response"].data)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.stock, 11)
        self.assertEqual(second.stock, 15)
        movements = list(StockMovement.objects.order_by("id"))
        product_moves = [
            movement for movement in movements if movement.product_id == first.pk
        ]
        self.assertEqual([movement.delta for movement in product_moves], [5, -4])
        self.assertEqual([movement.stock_after for movement in product_moves], [15, 11])

    def test_bulk_price_batch_excludes_second_price_writer(self):
        def start_batch(first, second):
            return self._api_post(
                self.catmgr.id,
                BULK_PRICE_URL,
                [
                    {"product_id": first.id, "price": "8.00"},
                    {"product_id": second.id, "price": "9.00"},
                ],
            )

        writer = {}

        def start_writer(first, second):
            def run_writer():
                close_old_connections()
                try:
                    self._long_lock_timeout()
                    client = APIClient()
                    client.force_authenticate(user=User.objects.get(pk=self.catmgr.id))
                    writer["response"] = client.patch(
                        f"/api/v1/store/products/{first.slug}/",
                        {"variants": [{"name": "One", "price": "6.00"}]},
                        format="json",
                    )
                except Exception as exc:  # pragma: no cover - surfaced below
                    writer["error"] = exc
                finally:
                    connection.close()

            writer["thread"] = threading.Thread(target=run_writer)
            writer["thread"].start()
            self._wait_for_blocked_advisory()

        first, second, _, response = self._run_while_batch_blocked(
            start_batch, start_writer, variants=True
        )
        writer["thread"].join(timeout=30)
        self.assertFalse(writer["thread"].is_alive())
        self.assertNotIn("error", writer, writer.get("error"))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(writer["response"].status_code, 200, writer["response"].data)
        self.assertEqual(first.variants.get().price, Decimal("6.00"))
        self.assertEqual(second.variants.get().price, Decimal("9.00"))
