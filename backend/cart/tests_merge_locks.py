"""The sign-in merge against catalogue writers, on real PostgreSQL."""

import unittest
from decimal import Decimal
from types import SimpleNamespace

from django.contrib import admin
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test import RequestFactory, TransactionTestCase, override_settings, tag

from cart.models import Cart, CartItem
from cart.services import merge_session_cart_into_user_cart
from cart.tests_write_races import _settle, _spawn, paused_at_sql
from products.models import Product, ProductVariant
from products.serializers import _ProductWriteSerializer


@tag("cart")
# Long enough to outwait the parked writer: these pin the lock order itself.
@override_settings(CART_LOCK_WAIT_MS=900)
@unittest.skipUnless(connection.vendor == "postgresql", "real row locks")
class MergeLockTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("m", "m@example.com", "x-Pass-123!")
        self.product = Product.objects.create(
            name="Rose",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=30,
            category="Floral",
        )
        self.variants = [
            self.product.variants.create(
                name=name, sku=f"ML-{name}", price=Decimal("10.00"), stock=10
            )
            for name in ("A", "B", "C")
        ]

    def _carts(self, guest, account=()):
        source = Cart.objects.create(session_id="guest")
        target = Cart.objects.create(user=self.user)
        for cart, indexes in ((source, guest), (target, account)):
            for index in indexes:
                CartItem.objects.create(
                    cart=cart, product=self.product, variant=self.variants[index]
                )

    def _sign_in(self):
        session = SimpleNamespace(session_key="guest", cycle_key=self.fail)
        merge_session_cart_into_user_cart(SimpleNamespace(session=session), self.user)

    def _during(self, writer, pattern, after=False):
        """Sign in while ``writer`` is parked at ``pattern``."""
        outcome, pids = {}, []
        with paused_at_sql(pattern, after=after) as (reached, release):
            first = _spawn("first", writer, outcome)
            self.assertTrue(reached.wait(timeout=20), outcome)
            second = _spawn("second", self._sign_in, outcome, pids)
            _settle(second, pids)
            release.set()
            first.join(timeout=30)
            second.join(timeout=30)
        self.assertEqual(outcome, {"first": None, "second": None})

    def _lines(self):
        return sorted(
            (line.variant.name, line.quantity)
            for line in CartItem.objects.select_related("variant")
        )

    def test_products_are_locked_lowest_first(self):
        other = Product.objects.create(
            name="Oud",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=30,
            category="Floral",
        )
        self._carts((0,))
        # The higher product's line is read first, so line order is not id order.
        source = Cart.objects.get(session_id="guest")
        CartItem.objects.filter(cart=source).delete()
        for product in (other, self.product):
            CartItem.objects.create(cart=source, product=product)
        outcome, pids = {}, []

        with override_settings(CART_LOCK_WAIT_MS=20000), transaction.atomic():
            Product.objects.select_for_update().get(pk=self.product.pk)
            merge = _spawn("merge", self._sign_in, outcome, pids)
            _settle(merge, pids)
            Product.objects.select_for_update(nowait=True).get(pk=other.pk)
        merge.join(timeout=30)

        self.assertEqual(outcome, {"merge": None})

    def test_admin_product_delete(self):
        self._carts((0, 1), (0,))
        request = RequestFactory().post("/")
        request.user = self.user
        doomed = Product.objects.filter(pk=self.product.pk)

        self._during(
            lambda: admin.site._registry[Product].delete_queryset(request, doomed),
            r'^DELETE FROM "cart_cartitem"',
        )

        self.assertEqual(self._lines(), [])

    def test_variant_delete(self):
        self._carts((0, 1), (0,))

        def delete():
            self.variants[1].delete()

        self._during(delete, r'^DELETE FROM "cart_cartitem"')

        self.assertEqual(self._lines(), [("A", 2)])

    def test_edit_of_several_skus(self):
        self._carts((1, 0))
        rows = [
            {"name": name, "price": "10.00", "sku": f"NEW-{name}"}
            for name in ("A", "B", "C")
        ]

        def edit():
            serializer = _ProductWriteSerializer(
                Product.objects.get(pk=self.product.pk),
                partial=True,
                data={"variants": rows},
                context={"request": SimpleNamespace(user=self.user)},
            )
            serializer.is_valid(raise_exception=True)
            with transaction.atomic():
                serializer.save()

        self._during(edit, r'^UPDATE "products_productvariant"', after=True)

        self.assertEqual(self._lines(), [("A", 1), ("B", 1)])
        self.assertEqual(
            ProductVariant.objects.filter(sku__startswith="NEW-").count(), 3
        )
