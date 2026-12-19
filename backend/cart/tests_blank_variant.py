from django.test import tag

from cart.models import Cart
from common.testing import ApiTestCase


@tag("cart")
class BlankVariantParityTests(ApiTestCase):
    """F8/#187: a blank ``variant_id`` (``""``/``None``) names no variant.

    POST already pins this: blank merges into the existing line without
    retargeting it. PATCH must agree -- blank keeps the line's current
    variant exactly like an absent key, never silently clearing it to a
    legacy line (which would re-price/re-gate on the product aggregate
    and resolve ambiguously at checkout for multi-variant products).
    """

    def setUp(self):
        self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(price="10.00", stock=10)
        self.variant_a = self.product.variants.get()
        self.variant_b = self.make_variant(
            product=self.product,
            name="Large",
            sku="BV-LARGE",
            price="20.00",
            stock=10,
        )

    def _add(self, variant_id, quantity):
        return self.client.post(
            "/api/v1/store/cart/",
            {
                "product_id": self.product.id,
                "variant_id": variant_id,
                "quantity": quantity,
            },
            format="json",
        )

    def _line(self):
        cart = Cart.objects.get(user__username="buyer")
        item = cart.items.get()
        return (item.variant_id, item.quantity)

    def test_post_blank_variant_on_existing_variant_line_keeps_it(self):
        self.assertEqual(self._add(self.variant_b.id, 1).status_code, 201)
        res = self._add("", 1)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["items"][0]["variant"], self.variant_b.id)
        self.assertEqual(res.data["items"][0]["quantity"], 2)
        self.assertEqual(self._line(), (self.variant_b.id, 2))

    def test_patch_blank_variant_on_existing_variant_line_keeps_it(self):
        add = self._add(self.variant_b.id, 1)
        self.assertEqual(add.status_code, 201, add.data)
        item_id = add.data["items"][0]["id"]
        res = self.client.patch(
            f"/api/v1/store/cart/{item_id}/",
            {"quantity": 2, "variant_id": ""},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["items"][0]["variant"], self.variant_b.id)
        self.assertEqual(res.data["items"][0]["quantity"], 2)
        self.assertEqual(self._line(), (self.variant_b.id, 2))

    def test_blank_variant_post_patch_parity(self):
        add = self._add(self.variant_b.id, 1)
        self.assertEqual(add.status_code, 201, add.data)
        item_id = add.data["items"][0]["id"]
        # POST "" re-add (+1): attribution kept, quantity summed.
        post = self._add("", 1)
        self.assertEqual(post.status_code, 201, post.data)
        self.assertEqual(self._line(), (self.variant_b.id, 2))
        # PATCH "" quantity set: same attribution, quantity set.
        patched = self.client.patch(
            f"/api/v1/store/cart/{item_id}/",
            {"quantity": 3, "variant_id": ""},
            format="json",
        )
        self.assertEqual(patched.status_code, 200, patched.data)
        self.assertEqual(self._line(), (self.variant_b.id, 3))
        # Null is the other blank form POST treats as no-variant-named.
        nulled = self.client.patch(
            f"/api/v1/store/cart/{item_id}/",
            {"quantity": 4, "variant_id": None},
            format="json",
        )
        self.assertEqual(nulled.status_code, 200, nulled.data)
        self.assertEqual(self._line(), (self.variant_b.id, 4))

    def test_patch_blank_variant_gates_on_kept_variant_stock(self):
        self.variant_b.stock = 2
        self.variant_b.save(update_fields=["stock"])
        add = self._add(self.variant_b.id, 1)
        self.assertEqual(add.status_code, 201, add.data)
        item_id = add.data["items"][0]["id"]
        # 3 > variant_b stock (2) but <= aggregate (10 + 2): the kept
        # variant, not the product aggregate, is the gate.
        res = self.client.patch(
            f"/api/v1/store/cart/{item_id}/",
            {"quantity": 3, "variant_id": ""},
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Not enough stock")
        self.assertEqual(self._line(), (self.variant_b.id, 1))

    def test_patch_blank_variant_refuses_retired_kept_variant(self):
        add = self._add(self.variant_b.id, 1)
        self.assertEqual(add.status_code, 201, add.data)
        item_id = add.data["items"][0]["id"]
        self.variant_b.is_active = False
        self.variant_b.save(update_fields=["is_active"])
        res = self.client.patch(
            f"/api/v1/store/cart/{item_id}/",
            {"quantity": 2, "variant_id": ""},
            format="json",
        )
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Product not found")
        self.assertEqual(self._line(), (self.variant_b.id, 1))
