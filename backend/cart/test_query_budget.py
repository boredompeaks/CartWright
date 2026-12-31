from datetime import UTC, datetime
from decimal import Decimal

from rest_framework.renderers import JSONRenderer

from cart.models import Cart, CartItem
from cart.serializers import CartSerializer
from cart.services import _merge_items

try:  # the prefetched helper this pin exists for
    from cart.serializers import serialize_cart
except ImportError:  # base before the PR
    serialize_cart = None
from common.testing import ApiTestCase
from orders.models import Coupon
from products.models import Product

FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class CartSerializationQueryBudgetTests(ApiTestCase):
    """The cart body is items -> product -> variants.

    ProductSerializer reads the variant list once per method field, so an
    unprefetched line costs one product query plus eight variant queries.
    The budget is a literal on purpose: a new query on the cart read path
    must be argued for, not absorbed.

    Line order is id order (CartItem.Meta.ordering), not heap order: a row
    relocated by a non-HOT UPDATE keeps its id position instead of moving to
    the heap end. That is the one intentional difference from the old response
    order; carts without a relocated row stay byte-identical.
    """

    def _seed(self):
        first = self.make_product(name="First", stock=10)
        self.make_variant(
            product=first, name="First B", sku="BUDGET-FB", price="6.50", stock=3
        )
        second = self.make_product(name="Second", stock=4)
        self.make_variant(
            product=second,
            name="Second retired",
            sku="BUDGET-SR",
            price="9.00",
            stock=2,
            is_active=False,
        )
        retired = Product.objects.create(
            name="Retired",
            description="Every variant is retired.",
            price=Decimal("7.50"),
            size=50,
            stock=6,
            category="Floral",
        )
        self.make_variant(
            product=retired,
            name="Retired only",
            sku="BUDGET-RO",
            price="8.00",
            stock=1,
            is_active=False,
        )
        legacy = Product.objects.create(
            name="Legacy",
            description="No variant rows.",
            price=Decimal("3.25"),
            size=50,
            stock=4,
            category="Floral",
        )

        cart = Cart.objects.create(session_id=self.client.session.session_key)
        cart.coupon = Coupon.objects.create(
            code="BUDGET10",
            discount_type="percentage",
            discount_value=Decimal("10.00"),
            valid_from=FIXED,
            valid_until=datetime(2027, 1, 1, tzinfo=UTC),
        )
        cart.save(update_fields=["coupon"])
        lines = [
            CartItem.objects.create(
                cart=cart,
                product=first,
                variant=first.variants.get(name="Default"),
                quantity=2,
            ),
            CartItem.objects.create(
                cart=cart,
                product=second,
                variant=second.variants.get(is_active=False),
            ),
            CartItem.objects.create(cart=cart, product=legacy, quantity=1),
            CartItem.objects.create(
                cart=cart, product=retired, variant=retired.variants.get()
            ),
        ]
        return cart, [line.id for line in lines]

    def test_cart_get_stays_within_query_budget(self):
        cart, item_ids = self._seed()

        # 5 + 1 for the product gallery prefetch (constant per cart).
        with self.assertNumQueries(6):
            res = self.client.get("/api/v1/store/cart/")

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(res.data["items"]), 4)
        self.assertEqual(res.data["coupon_code"], "BUDGET10")
        # Exact line order, not a mapping keyed by product: the prefetch must
        # not regroup the response by product.
        self.assertEqual([item["id"] for item in res.data["items"]], item_ids)
        by_product = {item["product"]["name"]: item for item in res.data["items"]}
        # Active-variant view: the retired sibling is not published, and the
        # legacy product falls back to its own columns.
        self.assertEqual(by_product["First"]["product"]["variant_count"], 2)
        self.assertEqual(by_product["Second"]["product"]["variant_count"], 1)
        self.assertEqual(by_product["Legacy"]["product"]["variant_count"], 0)
        # Strict variant authority: no legacy product-column fallback.
        self.assertIsNone(by_product["Legacy"]["product"]["price"])
        # All variants retired is not the legacy shape: no price at all, not
        # the product column. An active-only prefetch flips this to "7.50".
        self.assertEqual(by_product["Retired"]["product"]["variant_count"], 0)
        self.assertIsNone(by_product["Retired"]["product"]["price"])
        # Whole body byte-for-byte against the legacy serializer: both paths
        # answer id order, so normal carts stay identical; the merge pin below
        # covers the relocated row, the one intentional order change.
        legacy = CartSerializer(Cart.objects.get(pk=cart.pk)).data
        self.assertEqual(res.content, JSONRenderer().render(legacy))

    def test_empty_cart_get_stays_within_query_budget(self):
        Cart.objects.create(session_id=self.client.session.session_key)

        with self.assertNumQueries(3):
            res = self.client.get("/api/v1/store/cart/")

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["items"], [])

    def test_interleaved_cart_item_order_and_bytes_match_legacy(self):
        cart = Cart.objects.create(session_id=self.client.session.session_key)
        a = self.make_product(name="A", stock=5)
        # Sorts after "Default" so the legacy per-product query and the
        # prefetch agree on variant order; only the line order is under test.
        self.make_variant(product=a, name="Z second", sku="A-2", price="5.00", stock=5)
        b = self.make_product(name="B", stock=5)
        a1, a2 = list(a.variants.all())
        b1 = b.variants.get()
        # A, B, A: a join that groups by product would answer A, A, B.
        lines = [
            CartItem.objects.create(cart=cart, product=a, variant=a1),
            CartItem.objects.create(cart=cart, product=b, variant=b1),
            CartItem.objects.create(cart=cart, product=a, variant=a2),
        ]

        res = self.client.get("/api/v1/store/cart/")

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(
            [item["id"] for item in res.data["items"]],
            [line.id for line in lines],
        )
        legacy = CartSerializer(Cart.objects.get(pk=cart.pk)).data
        self.assertEqual(res.content, JSONRenderer().render(legacy))

    def test_merge_adopting_a_variant_keeps_id_order_on_both_paths(self):
        """A merge that gives a legacy line its variant is a non-HOT UPDATE.

        The updated row leaves its heap slot, so the old bare-FK order answered
        it last ([2, 1]). Line order is id order on purpose: the relocated row
        keeps its id position. That is the one intentional difference from the
        old heap order; every cart without a relocated row stays byte-identical.
        """
        cart = Cart.objects.create(session_id=self.client.session.session_key)
        # One variant only: the product's nested variant list is not under test
        # here, and two variants can reorder between the prefetch and the
        # legacy per-product query.
        first_product = Product.objects.create(
            name="Merged first",
            description="Adopts a variant.",
            price=Decimal("5.00"),
            size=50,
            stock=10,
            category="Floral",
        )
        second_product = self.make_product(name="Merged second", stock=10)
        variant = self.make_variant(
            product=first_product,
            name="Adopted",
            sku="MERGE-ADOPT",
            price="5.00",
            stock=5,
        )
        first = CartItem.objects.create(cart=cart, product=first_product)
        second = CartItem.objects.create(cart=cart, product=second_product)
        guest = Cart.objects.create(session_id="merge-guest")
        CartItem.objects.create(cart=guest, product=first_product, variant=variant)

        _merge_items(guest, cart)  # adopts the variant: UPDATE of the indexed FK

        res = self.client.get("/api/v1/store/cart/")
        legacy = CartSerializer(Cart.objects.get(pk=cart.pk)).data
        expected = [first.id, second.id]
        self.assertEqual([item["id"] for item in res.data["items"]], expected)
        self.assertEqual([item["id"] for item in legacy["items"]], expected)
        self.assertEqual(res.content, JSONRenderer().render(legacy))

    def test_serializing_a_concurrently_deleted_cart_does_not_raise(self):
        cart = Cart.objects.create(session_id=self.client.session.session_key)
        Cart.objects.filter(pk=cart.pk).delete()

        self.assertIsNotNone(serialize_cart, "serialize_cart is missing")
        data = serialize_cart(cart)

        self.assertEqual(data["items"], [])
