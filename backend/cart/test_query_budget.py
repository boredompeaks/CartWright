from datetime import UTC, datetime
from decimal import Decimal

from cart.models import Cart, CartItem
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
        legacy = Product.objects.create(
            name="Legacy",
            description="No variant rows.",
            price=Decimal("3.25"),
            size=50,
            stock=4,
            category="Floral",
        )

        self.client.get("/api/cart/")
        cart = Cart.objects.get()
        cart.coupon = Coupon.objects.create(
            code="BUDGET10",
            discount_type="percentage",
            discount_value=Decimal("10.00"),
            valid_from=FIXED,
            valid_until=datetime(2027, 1, 1, tzinfo=UTC),
        )
        cart.save(update_fields=["coupon"])
        CartItem.objects.create(
            cart=cart,
            product=first,
            variant=first.variants.get(name="Default"),
            quantity=2,
        )
        CartItem.objects.create(
            cart=cart, product=second, variant=second.variants.get(is_active=False)
        )
        CartItem.objects.create(cart=cart, product=legacy, quantity=1)
        return cart

    def test_cart_get_stays_within_query_budget(self):
        self._seed()

        with self.assertNumQueries(5):
            res = self.client.get("/api/cart/")

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(res.data["items"]), 3)
        self.assertEqual(res.data["coupon_code"], "BUDGET10")
        by_product = {item["product"]["name"]: item for item in res.data["items"]}
        # Active-variant view: the retired sibling is not published, and the
        # legacy product falls back to its own columns.
        self.assertEqual(by_product["First"]["product"]["variant_count"], 2)
        self.assertEqual(by_product["Second"]["product"]["variant_count"], 1)
        self.assertEqual(by_product["Legacy"]["product"]["variant_count"], 0)
        self.assertEqual(by_product["Legacy"]["product"]["price"], "3.25")
