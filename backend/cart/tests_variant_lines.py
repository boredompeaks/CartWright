from django.db import IntegrityError, transaction
from django.test import tag

from cart.models import Cart, CartItem
from cart.services import _merge_items
from common.testing import ApiTestCase
from orders.models import Order
from orders.views.checkout import _mint_order_reservations
from products.models import StockReservation


@tag("cart")
class MultiVariantLineTests(ApiTestCase):
    def setUp(self):
        self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(price="10.00", stock=10)
        self.variant_a = self.product.variants.get()
        self.variant_b = self.make_variant(
            product=self.product,
            name="Large",
            sku="VL-LARGE",
            price="20.00",
            stock=10,
        )

    def _add(self, variant_id, quantity):
        return self.client.post(
            "/api/cart/",
            {
                "product_id": self.product.id,
                "variant_id": variant_id,
                "quantity": quantity,
            },
            format="json",
        )

    def _lines(self, cart):
        return sorted((item.variant_id, item.quantity) for item in cart.items.all())

    def test_two_variants_same_product_coexist_as_separate_lines(self):
        self.assertEqual(self._add(self.variant_a.id, 2).status_code, 201)
        res = self._add(self.variant_b.id, 3)
        self.assertEqual(res.status_code, 201, res.data)
        cart = Cart.objects.get(user__username="buyer")
        self.assertEqual(
            self._lines(cart),
            [(self.variant_a.id, 2), (self.variant_b.id, 3)],
        )
        self.assertEqual(len(res.data["items"]), 2)

    def test_readd_same_variant_merges_into_its_line_only(self):
        self.assertEqual(self._add(self.variant_a.id, 2).status_code, 201)
        self.assertEqual(self._add(self.variant_b.id, 3).status_code, 201)
        res = self._add(self.variant_a.id, 1)
        self.assertEqual(res.status_code, 201, res.data)
        cart = Cart.objects.get(user__username="buyer")
        self.assertEqual(
            self._lines(cart),
            [(self.variant_a.id, 3), (self.variant_b.id, 3)],
        )

    def test_variantless_add_beside_two_variants_refused_checkout_intact(self):
        self.assertEqual(self._add(self.variant_a.id, 2).status_code, 201)
        self.assertEqual(self._add(self.variant_b.id, 1).status_code, 201)
        res = self.client.post(
            "/api/cart/",
            {"product_id": self.product.id, "quantity": 1},
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "variant_id is required")
        cart = Cart.objects.get(user__username="buyer")
        self.assertEqual(
            self._lines(cart),
            [(self.variant_a.id, 2), (self.variant_b.id, 1)],
        )
        placed = self.checkout()
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get(pk=placed.data["id"])
        self.assertEqual(order.items.count(), 2)

    def test_db_constraint_keyed_by_cart_product_variant(self):
        cart = Cart.objects.create(session_id="vl-constraint")
        CartItem.objects.create(
            cart=cart, product=self.product, variant=self.variant_a, quantity=1
        )
        CartItem.objects.create(
            cart=cart, product=self.product, variant=self.variant_b, quantity=1
        )
        CartItem.objects.create(cart=cart, product=self.product, quantity=1)
        self.assertEqual(cart.items.count(), 3)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                CartItem.objects.create(
                    cart=cart,
                    product=self.product,
                    variant=self.variant_a,
                    quantity=1,
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                CartItem.objects.create(cart=cart, product=self.product, quantity=1)
        self.assertEqual(cart.items.count(), 3)

    def test_checkout_creates_two_distinct_order_lines(self):
        self.assertEqual(self._add(self.variant_a.id, 2).status_code, 201)
        self.assertEqual(self._add(self.variant_b.id, 1).status_code, 201)
        placed = self.checkout()
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get(pk=placed.data["id"])
        self.assertEqual(order.items.count(), 2)
        self.assertEqual(
            sorted(
                (item.variant_id, item.quantity, item.product_id)
                for item in order.items.all()
            ),
            [
                (self.variant_a.id, 2, self.product.id),
                (self.variant_b.id, 1, self.product.id),
            ],
        )

    def _holds(self, order):
        return {
            (hold.variant_id, hold.quantity, hold.status)
            for hold in order.stock_reservations.all()
        }

    def test_checkout_mints_one_hold_per_variant_replay_keeps_both(self):
        self.assertEqual(self._add(self.variant_a.id, 2).status_code, 201)
        self.assertEqual(self._add(self.variant_b.id, 1).status_code, 201)
        placed = self.checkout()
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get(pk=placed.data["id"])
        expected = {
            (self.variant_a.id, 2, StockReservation.Status.ACTIVE),
            (self.variant_b.id, 1, StockReservation.Status.ACTIVE),
        }
        self.assertEqual(order.stock_reservations.count(), 2)
        self.assertEqual(self._holds(order), expected)
        buyer = order.user
        _mint_order_reservations(
            order, order.items.select_related("product").all(), buyer
        )
        self.assertEqual(order.stock_reservations.count(), 2)
        self.assertEqual(self._holds(order), expected)

    def test_two_variant_holds_convert_on_capture(self):
        self.assertEqual(self._add(self.variant_a.id, 2).status_code, 201)
        self.assertEqual(self._add(self.variant_b.id, 1).status_code, 201)
        placed = self.checkout()
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get(pk=placed.data["id"])
        self.razorpay_mock()
        self.client.post("/api/orders/payment/", {"order_id": order.id}, format="json")
        verified = self.client.post(
            "/api/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": "order_TEST0001",
                "razorpay_payment_id": "pay_TEST0001",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(verified.status_code, 200, verified.data)
        self.assertEqual(
            self._holds(order),
            {
                (self.variant_a.id, 2, StockReservation.Status.CONVERTED),
                (self.variant_b.id, 1, StockReservation.Status.CONVERTED),
            },
        )
        self.variant_a.refresh_from_db()
        self.variant_b.refresh_from_db()
        self.assertEqual((self.variant_a.stock, self.variant_b.stock), (8, 9))

    def test_signin_merge_keeps_different_variants_separate(self):
        source = Cart.objects.create(session_id="vl-source")
        target = Cart.objects.create(session_id="vl-target")
        CartItem.objects.create(
            cart=source, product=self.product, variant=self.variant_a, quantity=2
        )
        CartItem.objects.create(
            cart=target, product=self.product, variant=self.variant_b, quantity=1
        )
        _merge_items(source, target)
        self.assertEqual(
            self._lines(target),
            [(self.variant_a.id, 2), (self.variant_b.id, 1)],
        )

    def test_signin_merge_same_variant_sums_into_one_line(self):
        source = Cart.objects.create(session_id="vl-source-same")
        target = Cart.objects.create(session_id="vl-target-same")
        CartItem.objects.create(
            cart=source, product=self.product, variant=self.variant_a, quantity=1
        )
        CartItem.objects.create(
            cart=target, product=self.product, variant=self.variant_a, quantity=2
        )
        _merge_items(source, target)
        self.assertEqual(self._lines(target), [(self.variant_a.id, 3)])

    def test_signin_merge_legacy_source_folds_into_sole_variant_line(self):
        source = Cart.objects.create(session_id="vl-legacy-source")
        target = Cart.objects.create(session_id="vl-legacy-target")
        CartItem.objects.create(cart=source, product=self.product, quantity=2)
        CartItem.objects.create(
            cart=target, product=self.product, variant=self.variant_b, quantity=1
        )
        _merge_items(source, target)
        self.assertEqual(
            {(i.variant_id, i.quantity) for i in target.items.all()},
            {(self.variant_b.id, 3)},
        )

    def test_signin_merge_legacy_source_stays_legacy_beside_two_variants(self):
        source = Cart.objects.create(session_id="vl-legacy-two-src")
        target = Cart.objects.create(session_id="vl-legacy-two-tgt")
        CartItem.objects.create(cart=source, product=self.product, quantity=2)
        CartItem.objects.create(
            cart=target, product=self.product, variant=self.variant_a, quantity=1
        )
        CartItem.objects.create(
            cart=target, product=self.product, variant=self.variant_b, quantity=1
        )
        _merge_items(source, target)
        self.assertEqual(
            {(i.variant_id, i.quantity) for i in target.items.all()},
            {(None, 2), (self.variant_a.id, 1), (self.variant_b.id, 1)},
        )

    def test_signin_merge_variant_adopts_legacy_not_sibling_variant(self):
        source = Cart.objects.create(session_id="vl-adopt-src")
        target = Cart.objects.create(session_id="vl-adopt-tgt")
        CartItem.objects.create(
            cart=source, product=self.product, variant=self.variant_a, quantity=2
        )
        CartItem.objects.create(cart=target, product=self.product, quantity=1)
        CartItem.objects.create(
            cart=target, product=self.product, variant=self.variant_b, quantity=1
        )
        _merge_items(source, target)
        self.assertEqual(
            {(i.variant_id, i.quantity) for i in target.items.all()},
            {(self.variant_a.id, 3), (self.variant_b.id, 1)},
        )

    def test_signin_merge_legacy_source_ignores_other_product_line(self):
        other = self.make_product(name="Other Rose", price="10.00", stock=10)
        other_variant = other.variants.get()
        source = Cart.objects.create(session_id="vl-other-src")
        target = Cart.objects.create(session_id="vl-other-tgt")
        CartItem.objects.create(cart=source, product=self.product, quantity=2)
        CartItem.objects.create(
            cart=target, product=other, variant=other_variant, quantity=1
        )
        _merge_items(source, target)
        self.assertEqual(
            {(i.product_id, i.variant_id, i.quantity) for i in target.items.all()},
            {(other.id, other_variant.id, 1), (self.product.id, None, 2)},
        )

    def test_signin_merge_adopt_ignores_source_carts_own_legacy_line(self):
        source = Cart.objects.create(session_id="vl-adopt-own-src")
        target = Cart.objects.create(session_id="vl-adopt-own-tgt")
        CartItem.objects.create(cart=source, product=self.product, quantity=5)
        CartItem.objects.create(
            cart=source, product=self.product, variant=self.variant_a, quantity=2
        )
        CartItem.objects.create(cart=target, product=self.product, quantity=1)
        _merge_items(source, target)
        self.assertEqual(
            {(i.variant_id, i.quantity) for i in target.items.all()},
            {(self.variant_a.id, 8)},
        )

    def test_signin_merge_adopt_skips_other_product_legacy_line(self):
        other = self.make_product(name="Legacy Other", price="10.00", stock=10)
        source = Cart.objects.create(session_id="vl-adopt-other-src")
        target = Cart.objects.create(session_id="vl-adopt-other-tgt")
        CartItem.objects.create(
            cart=source, product=self.product, variant=self.variant_a, quantity=2
        )
        CartItem.objects.create(cart=target, product=other, quantity=1)
        CartItem.objects.create(cart=target, product=self.product, quantity=1)
        _merge_items(source, target)
        self.assertEqual(
            {(i.product_id, i.variant_id, i.quantity) for i in target.items.all()},
            {
                (other.id, None, 1),
                (self.product.id, self.variant_a.id, 3),
            },
        )

    def test_patch_retarget_onto_existing_variant_line_is_refused(self):
        self.assertEqual(self._add(self.variant_a.id, 2).status_code, 201)
        self.assertEqual(self._add(self.variant_b.id, 3).status_code, 201)
        cart = Cart.objects.get(user__username="buyer")
        item_a = cart.items.get(variant=self.variant_a)
        res = self.client.patch(
            f"/api/cart/{item_a.id}/",
            {"quantity": 2, "variant_id": self.variant_b.id},
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data["error"], "Product already in cart with a different variant"
        )
        self.assertEqual(
            self._lines(cart),
            [(self.variant_a.id, 2), (self.variant_b.id, 3)],
        )
