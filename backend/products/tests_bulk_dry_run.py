"""``?dry_run=true`` on the bulk price and stock endpoints."""

import json
from decimal import Decimal

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Group
from django.test import tag

from common.models import AuditEvent, IdempotencyRecord, NotificationIntent
from common.roles import ROLE_ADMIN, ROLE_CATALOGUE, ROLE_INVENTORY
from common.testing import ApiTestCase
from products.models import Product, ProductVariant, StockMovement

PRICE = "/api/v1/admin/products/bulk-price/"
STOCK = "/api/v1/admin/products/bulk-stock/"


@tag("products")
class BulkDryRunTests(ApiTestCase):
    def setUp(self):
        self.login_role(ROLE_ADMIN)
        self.product, self.variant = self.listed("Rose", stock=10)

    def login_role(self, role):
        user = self.make_user(f"staff-{role}")
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        user.groups.add(Group.objects.get_or_create(name=role)[0])
        self.client.force_authenticate(user)

    def listed(self, name, stock):
        product = Product.objects.create(
            name=name, description="d", price=Decimal("1.00"), size=50, category="F"
        )
        variant = ProductVariant.objects.create(
            product=product, name="50ml", price=Decimal("499.99"), stock=stock
        )
        return product, variant

    def post(self, path, *items, query="?dry_run=true"):
        return self.client.post(f"{path}{query}", {"items": items}, format="json")

    def snapshot(self):
        return (
            list(Product.objects.order_by("pk").values()),
            list(ProductVariant.objects.order_by("pk").values()),
            [
                model.objects.count()
                for model in (
                    StockMovement,
                    LogEntry,
                    AuditEvent,
                    NotificationIntent,
                    IdempotencyRecord,
                )
            ],
        )

    def test_prices_are_shown_then_match_the_real_write(self):
        item = {"product_id": self.product.pk, "price": "450"}
        before = self.snapshot()

        shown = self.post(PRICE, item)

        self.assertEqual(shown.status_code, 200, shown.data)
        self.assertEqual(
            shown.json(),
            {
                "updated": [],
                "dry_run": True,
                "preview": [
                    {
                        "product_id": self.product.pk,
                        "current_price": "499.99",
                        "resulting_price": "450.00",
                    }
                ],
            },
        )
        self.assertEqual(self.snapshot(), before)
        real = self.post(PRICE, item, query="")
        self.assertEqual(
            real.json(),
            {"updated": [{"product_id": self.product.pk, "price": "450.00"}]},
        )

    def test_stock_is_shown_then_matches_the_real_write(self):
        sold_out, empty = self.listed("Oud", stock=0)
        items = [
            {"product_id": self.product.pk, "delta": -10, "reason": "damage"},
            # Crosses back into stock, which for real notifies waiting customers.
            {"product_id": sold_out.pk, "delta": 5, "reason": "restock"},
        ]
        before = self.snapshot()

        shown = self.post(STOCK, *items)

        self.assertEqual(shown.status_code, 200, shown.data)
        self.assertEqual(shown.json()["adjusted"], [])
        self.assertEqual(
            shown.json()["preview"],
            [
                {
                    "product_id": self.product.pk,
                    "variant_id": self.variant.pk,
                    "delta": -10,
                    "current_stock": 10,
                    "resulting_stock": 0,
                },
                {
                    "product_id": sold_out.pk,
                    "variant_id": empty.pk,
                    "delta": 5,
                    "current_stock": 0,
                    "resulting_stock": 5,
                },
            ],
        )
        self.assertEqual(self.snapshot(), before)
        real = self.post(STOCK, *items, query="")
        self.assertEqual(real.status_code, 201, real.data)
        self.assertEqual(
            [row["stock_after"] for row in real.json()["adjusted"]], [0, 5]
        )

    def test_refusals_are_those_of_the_real_write(self):
        pk = self.product.pk
        for path, item in [
            (PRICE, {"product_id": pk, "price": "-1"}),
            (PRICE, {"product_id": 999999, "price": "1"}),
            (STOCK, {"product_id": pk, "delta": -11, "reason": "damage"}),
            (STOCK, {"product_id": pk, "delta": 2**63, "reason": "restock"}),
            (STOCK, {"product_id": pk, "delta": 1, "reason": "nonsense"}),
        ]:
            with self.subTest(item=item):
                shown = self.post(path, item)
                self.assertEqual(shown.status_code, 400, shown.data)
                self.assertEqual(shown.json(), self.post(path, item, query="").json())

    def test_it_needs_the_role_of_the_real_write(self):
        price = {"product_id": self.product.pk, "price": "450"}
        stock = {"product_id": self.product.pk, "delta": 1, "reason": "restock"}
        self.login_role(ROLE_INVENTORY)
        self.assertEqual(self.post(PRICE, price).status_code, 403)
        self.login_role(ROLE_CATALOGUE)
        self.assertEqual(self.post(STOCK, stock).status_code, 403)

    def test_a_misspelt_flag_is_refused_not_ignored(self):
        item = {"product_id": self.product.pk, "price": "450"}
        before = self.snapshot()
        for flag in ("1", "yes", ""):
            with self.subTest(flag):
                response = self.post(PRICE, item, query=f"?dry_run={flag}")
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.post(PRICE, item, query="?dry_run=TRUE").status_code, 200)
        self.assertEqual(self.snapshot(), before)
        real = self.post(PRICE, item, query="?dry_run=false")
        self.assertNotEqual(real.json()["updated"], [])

    def test_a_query_that_could_mean_preview_never_writes(self):
        before = self.snapshot()
        for path, item in [
            (PRICE, {"product_id": self.product.pk, "price": "450"}),
            (STOCK, {"product_id": self.product.pk, "delta": 1, "reason": "restock"}),
        ]:
            for query in (
                "?dry_run=true&dry_run=false",
                "?dry_run=false&dry_run=true",
                "?dryrun=true",
                "?dry-run=true",
                "?dry_run=false&preview=true",
            ):
                with self.subTest(path=path, query=query):
                    response = self.post(path, item, query=query)
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertIn("Nothing was changed", response.json()["error"])
                    self.assertEqual(self.snapshot(), before)

    def test_a_note_that_cannot_be_stored_is_refused_with_or_without_preview(self):
        before = self.snapshot()
        for note in ("a\x00b", "a\ud800b"):
            item = {
                "product_id": self.product.pk,
                "delta": 1,
                "reason": "restock",
                "note": note,
            }
            with self.subTest(note=ascii(note)):
                # Escaped by hand: the test client cannot encode a lone surrogate.
                body = json.dumps({"items": [item]})
                shown, real = (
                    self.client.post(
                        f"{STOCK}{query}", body, content_type="application/json"
                    )
                    for query in ("?dry_run=true", "")
                )
                self.assertEqual([shown.status_code, real.status_code], [400, 400])
                self.assertEqual(shown.json(), real.json())
                self.assertIn("items[0].note", shown.json()["error"])
                self.assertEqual(self.snapshot(), before)
