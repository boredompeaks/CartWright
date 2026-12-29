"""V2 product API contract: the variant table is the price/stock authority.

Every assertion reads the HTTP body (or the row it names), never a serializer
attribute, so a base run fails by assertion rather than import or attribute
error.
"""

from decimal import Decimal

from django.test import tag

from common.testing import ApiTestCase
from products.models import Product, ProductVariant


def write_payload(name, price="99.00", stock=9):
    # Strict cutover: the product carries identity only; price/stock live on
    # the required nested variants.
    return {
        "name": name,
        "description": "A fragrance with cedar and amber notes.",
        "category": "Woody",
        "variants": [{"name": "Default", "price": price, "stock": stock}],
    }


@tag("products")
class ProductVariantReadContractTests(ApiTestCase):
    def _three_active_variants(self):
        product = self.make_product(name="Matrix Rose", price="30.00", stock=3)
        self.make_variant(
            product=product,
            name="Petite",
            sku="MR-PETITE",
            price="10.00",
            stock=1,
        )
        self.make_variant(
            product=product,
            name="Grande",
            sku="MR-GRANDE",
            price="20.00",
            stock=2,
        )
        self.make_variant(
            product=product,
            name="Retired",
            sku="MR-RETIRED",
            price="1.00",
            stock=99,
            is_active=False,
        )
        return product

    def test_public_list_derives_price_stock_and_the_active_variant_set(self):
        product = self._three_active_variants()

        res = self.client.get("/api/v1/store/products/")

        self.assertEqual(res.status_code, 200, res.data)
        row = next(
            (item for item in res.data["results"] if item.get("slug") == product.slug),
            {},
        )
        self.assertEqual(row.get("price"), "10.00")
        self.assertEqual(row.get("stock"), 6)
        self.assertTrue(row.get("in_stock"))
        self.assertEqual(row.get("variant_count"), 3)
        self.assertEqual(len(row.get("variants") or []), 3)
        self.assertEqual(
            [variant.get("name") for variant in row.get("variants") or []],
            ["Default", "Petite", "Grande"],
        )

        filtered = self.client.get("/api/v1/store/products/", {"category": "FLORAL"})
        self.assertEqual(filtered.status_code, 200, filtered.data)
        self.assertIn(
            product.slug, [item.get("slug") for item in filtered.data["results"]]
        )

    def test_price_filters_use_the_minimum_active_variant_price(self):
        cheap = self.make_product(name="Cheap Oud", price="900.00", stock=0)
        self.make_variant(product=cheap, name="Cheap Small", price="100.00", stock=0)
        self.make_variant(product=cheap, name="Cheap Large", price="300.00", stock=0)
        pricey = self.make_product(name="Pricey Oud", price="1000.00", stock=0)
        self.make_variant(product=pricey, name="Pricey Small", price="200.00", stock=0)
        self.make_variant(product=pricey, name="Pricey Large", price="400.00", stock=0)
        # Decouple the legacy column: this is V1's unbackfilled shape, and the
        # payload must not read it.
        Product.objects.filter(pk=pricey.pk).update(price=Decimal("1.00"))

        res = self.client.get("/api/v1/store/products/", {"max_price": "150"})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 1, res.data)
        self.assertEqual([row.get("slug") for row in res.data["results"]], [cheap.slug])

        res = self.client.get("/api/v1/store/products/", {"max_price": "100"})
        self.assertEqual(res.data["count"], 1, res.data)
        self.assertEqual([row.get("slug") for row in res.data["results"]], [cheap.slug])

        res = self.client.get("/api/v1/store/products/", {"min_price": "150"})
        self.assertEqual(res.data["count"], 1, res.data)
        self.assertEqual(
            [row.get("slug") for row in res.data["results"]], [pricey.slug]
        )

        res = self.client.get("/api/v1/store/products/", {"min_price": "200"})
        self.assertEqual(res.data["count"], 1, res.data)
        self.assertEqual(
            [row.get("slug") for row in res.data["results"]], [pricey.slug]
        )

    def test_price_ordering_uses_the_minimum_active_variant_price(self):
        cheap = self.make_product(name="Cheap Oud", price="900.00", stock=0)
        self.make_variant(product=cheap, name="Cheap Small", price="100.00", stock=0)
        self.make_variant(product=cheap, name="Cheap Large", price="300.00", stock=0)
        pricey = self.make_product(name="Pricey Oud", price="1000.00", stock=0)
        self.make_variant(product=pricey, name="Pricey Small", price="200.00", stock=0)
        self.make_variant(product=pricey, name="Pricey Large", price="400.00", stock=0)
        Product.objects.filter(pk=pricey.pk).update(price=Decimal("1.00"))

        res = self.client.get("/api/v1/store/products/", {"ordering": "price"})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            [row.get("slug") for row in res.data["results"]],
            [cheap.slug, pricey.slug],
        )

        res = self.client.get("/api/v1/store/products/", {"ordering": "-price"})
        self.assertEqual(
            [row.get("slug") for row in res.data["results"]],
            [pricey.slug, cheap.slug],
        )

    def test_name_ordering_keeps_serving_the_variant_derived_payload(self):
        alpha = self.make_product(name="Alpha Rose", price="10.00")
        beta = self.make_product(name="Beta Rose", price="20.00")

        res = self.client.get("/api/v1/store/products/", {"ordering": "name"})

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            [row.get("slug") for row in res.data["results"]],
            [alpha.slug, beta.slug],
        )
        self.assertEqual(res.data["results"][0].get("variant_count"), 1)

        fallback = self.client.get("/api/v1/store/products/", {"ordering": "stock"})
        self.assertEqual(fallback.status_code, 200, fallback.data)
        self.assertEqual(
            [row.get("slug") for row in fallback.data["results"]],
            [beta.slug, alpha.slug],
        )

    def test_search_matches_an_active_variant_sku(self):
        product = self.make_product(name="Cedar Noir", price="50.00")
        self.make_variant(
            product=product,
            name="Travel",
            sku="CEDAR-TRAVEL-777",
            price="5.00",
        )

        res = self.client.get("/api/v1/store/products/", {"search": "travel-777"})

        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn(product.slug, [row.get("slug") for row in res.data["results"]])

    def test_public_list_hides_a_product_with_no_active_variant(self):
        hidden = self.make_product(name="Hidden Rose", price="10.00")
        self.update_variants(hidden, is_active=False)
        visible = self.make_product(name="Visible Rose", price="12.00")

        res = self.client.get("/api/v1/store/products/")

        self.assertEqual(res.status_code, 200, res.data)
        slugs = [row.get("slug") for row in res.data["results"]]
        self.assertIn(visible.slug, slugs)
        self.assertNotIn(hidden.slug, slugs)

    def test_public_detail_404s_when_every_variant_is_inactive(self):
        product = self.make_product(name="Retired Rose", price="10.00")
        self.update_variants(product, is_active=False)

        res = self.client.get(f"/api/v1/store/products/{product.slug}/")

        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data.get("error"), "Product not found")

    def test_staff_detail_and_list_expose_inactive_variants(self):
        product = self.make_product(name="Staff Rose", price="30.00")
        self.make_variant(
            product=product,
            name="Retired",
            price="1.00",
            stock=5,
            is_active=False,
        )
        self.make_staff()
        self.api_login("staff")

        detail = self.client.get(f"/api/v1/store/products/{product.slug}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data.get("variant_count"), 2)
        self.assertEqual(
            [variant.get("name") for variant in detail.data.get("variants") or []],
            ["Default", "Retired"],
        )
        self.assertEqual(detail.data.get("price"), "30.00")
        self.assertEqual(detail.data.get("stock"), 10)

        listing = self.client.get("/api/v1/store/products/")
        self.assertEqual(listing.status_code, 200, listing.data)
        row = next(
            (
                item
                for item in listing.data["results"]
                if item.get("slug") == product.slug
            ),
            {},
        )
        self.assertEqual(len(row.get("variants") or []), 2)

    def test_staff_detail_serves_a_product_with_no_active_variant(self):
        product = self.make_product(name="Dormant Rose", price="10.00")
        self.update_variants(product, is_active=False)
        self.make_staff()
        self.api_login("staff")

        res = self.client.get(f"/api/v1/store/products/{product.slug}/")

        self.assertEqual(res.status_code, 200, res.data)
        self.assertIsNone(res.data.get("price"))
        self.assertEqual(res.data.get("stock"), 0)
        self.assertFalse(res.data.get("in_stock"))
        self.assertEqual(res.data.get("variant_count"), 1)

    def test_derived_price_ignores_an_unpriced_active_variant(self):
        product = self.make_product(name="Quote Rose", price="77.00", stock=1)
        self.make_variant(product=product, name="Quote", price=None, stock=0)

        res = self.client.get(f"/api/v1/store/products/{product.slug}/")

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data.get("price"), "77.00")
        self.assertEqual(res.data.get("variant_count"), 2)
        self.assertEqual(res.data.get("stock"), 1)


@tag("products")
class ProductVariantWriteContractTests(ApiTestCase):
    def setUp(self):
        self.make_staff()
        self.api_login("staff")

    def test_staff_create_with_an_explicit_empty_variant_list_is_400(self):
        payload = write_payload("Empty Rose")
        payload["variants"] = []

        res = self.client.post("/api/v1/store/products/", payload, format="json")

        self.assertEqual(res.status_code, 400, res.data)
        self.assertTrue(
            "variants" in res.data or "variants" in res.data.get("details", {}),
            res.data,
        )
        self.assertFalse(Product.objects.filter(name="Empty Rose").exists())

    def test_staff_create_with_two_variants_persists_both_rows(self):
        payload = write_payload("Two Rose")
        payload["variants"] = [
            {
                "name": "Small",
                "sku": "",
                "price": "5.50",
                "stock": 2,
            },
            {
                # Blank sku and an omitted price are the model's own defaults.
                "name": "Large",
                "stock": 3,
            },
        ]

        res = self.client.post("/api/v1/store/products/", payload, format="json")

        self.assertEqual(res.status_code, 201, res.data)
        body = res.data
        self.assertEqual(body.get("price"), "5.50")
        self.assertEqual(body.get("stock"), 5)
        self.assertEqual(body.get("variant_count"), 2)
        self.assertEqual(len(body.get("variants") or []), 2)
        self.assertEqual(
            {variant.get("name") for variant in body.get("variants") or []},
            {"Small", "Large"},
        )
        product = Product.objects.get(slug=body.get("slug"))
        small = product.variants.get(name="Small")
        self.assertEqual(small.price, Decimal("5.50"))
        self.assertEqual(small.stock, 2)
        self.assertTrue(small.sku)
        large = product.variants.get(name="Large")
        self.assertIsNone(large.price)
        self.assertEqual(large.stock, 3)
        self.assertTrue(large.sku)
        # The legacy columns are inert defaults now; the variant rows carry
        # 5.50 / 5 and the read payload is variant-derived.
        self.assertEqual(product.price, Decimal("0.00"))
        self.assertEqual(product.stock, 0)

    def test_staff_patch_replaces_the_variant_set(self):
        product = self.make_product(name="Patch Rose", price="30.00", stock=3)

        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {
                "variants": [
                    {"name": "One", "price": "4.00", "stock": 1},
                    {
                        "name": "Two",
                        "price": "8.00",
                        "stock": 2,
                        "is_active": False,
                    },
                ]
            },
            format="json",
        )

        self.assertEqual(res.status_code, 200, res.data)
        body = res.data
        self.assertEqual(len(body.get("variants") or []), 2)
        self.assertEqual(
            {variant.get("name") for variant in body.get("variants") or []},
            {"One", "Two"},
        )
        self.assertEqual(body.get("price"), "4.00")
        self.assertEqual(ProductVariant.objects.filter(product=product).count(), 2)

    def test_staff_patch_with_an_explicit_empty_variant_list_is_400(self):
        product = self.make_product(name="Keep Rose", price="30.00", stock=3)

        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/", {"variants": []}, format="json"
        )

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(ProductVariant.objects.filter(product=product).count(), 1)

    def test_staff_patch_with_an_incomplete_variant_row_is_400(self):
        product = self.make_product(name="Incomplete Rose", price="30.00", stock=10)
        # Observe a 5xx as a response instead of letting the client re-raise it:
        # the pre-fix head must fail this test by assertion, not by exception.
        self.client.raise_request_exception = False

        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {"variants": [{"price": "4.00", "stock": 1}]},
            format="json",
        )

        self.assertEqual(res.status_code, 400)
        self.assertIn("variants", res.data.get("details", {}))
        product.refresh_from_db()
        self.assertEqual(product.price, Decimal("30.00"))
        self.assertEqual(product.stock, 10)
        self.assertEqual(ProductVariant.objects.filter(product=product).count(), 1)

    def test_staff_write_responses_include_inactive_variants(self):
        payload = write_payload("Dormant Created")
        payload["variants"] = [
            {"name": "Live", "price": "5.00", "stock": 1},
            {
                "name": "Dormant",
                "price": "1.00",
                "stock": 0,
                "is_active": False,
            },
        ]

        created = self.client.post("/api/v1/store/products/", payload, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(len(created.data.get("variants") or []), 2)
        self.assertEqual(created.data.get("price"), "5.00")
        self.assertEqual(created.data.get("stock"), 1)

        replaced = self.client.put(
            f"/api/v1/store/products/{created.data.get('slug')}/",
            {
                **write_payload("Dormant Created"),
                "variants": [
                    {"name": "Live Two", "price": "6.00", "stock": 2},
                    {
                        "name": "Dormant Two",
                        "price": "1.00",
                        "stock": 0,
                        "is_active": False,
                    },
                ],
            },
            format="json",
        )
        self.assertEqual(replaced.status_code, 200, replaced.data)
        self.assertEqual(len(replaced.data.get("variants") or []), 2)
        self.assertEqual(replaced.data.get("price"), "6.00")
        self.assertEqual(replaced.data.get("stock"), 2)

    def test_create_with_a_null_variant_price_has_no_legacy_fallback(self):
        payload = write_payload("Quote Rose")
        payload["variants"] = [{"name": "Quoted", "price": None, "stock": 0}]

        res = self.client.post("/api/v1/store/products/", payload, format="json")

        self.assertEqual(res.status_code, 201, res.data)
        self.assertIsNone(res.data.get("price"))
        self.assertEqual(res.data.get("stock"), 0)
        self.assertEqual(res.data.get("variant_count"), 1)
        product = Product.objects.get(slug=res.data.get("slug"))
        self.assertEqual(product.price, Decimal("0.00"))
        self.assertEqual(product.stock, 0)

    def test_duplicate_variant_names_are_rejected_with_400(self):
        payload = write_payload("Duplicate Rose")
        payload["variants"] = [
            {"name": "Same", "price": "1.00", "stock": 1},
            {"name": " same ", "price": "2.00", "stock": 2},
        ]

        res = self.client.post("/api/v1/store/products/", payload, format="json")

        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("variants", res.data.get("details", {}))
        self.assertFalse(Product.objects.filter(name="Duplicate Rose").exists())
