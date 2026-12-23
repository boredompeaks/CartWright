"""Product writers must admit the deferred FK's KEY SHARE at COMMIT.

Each case holds one products-side writer's row locks open (its transaction is
not yet committed) and commits a child row from a second connection.
"""

import threading
import unittest
from datetime import timedelta
from decimal import Decimal

from django.contrib import admin
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import OperationalError, connection, transaction
from django.test import RequestFactory, TransactionTestCase, tag
from django.utils import timezone

from cart.models import Cart, CartItem
from orders.models import Order
from products.models import Product, ProductVariant, StockMovement, StockReservation
from products.serializers import _ProductWriteSerializer


@tag("products")
@unittest.skipUnless(connection.vendor == "postgresql", "real PG lock proof")
class ProductWriterKeyShareTests(TransactionTestCase):
    def setUp(self):
        self.product = Product.objects.create(
            name="Held Rose",
            description="d",
            price=Decimal("100.00"),
            size=50,
            stock=10,
            category="Floral",
        )
        self.first = ProductVariant.objects.create(
            product=self.product,
            name="First",
            sku="KS-FIRST",
            price=Decimal("100.00"),
            stock=10,
        )
        self.second = ProductVariant.objects.create(
            product=self.product,
            name="Second",
            sku="KS-SECOND",
            price=Decimal("100.00"),
            stock=4,
        )
        self.staff = User.objects.create_superuser(
            "ks-staff", "ks-staff@example.com", "S3cure-Passphrase!"
        )
        self.cart = Cart.objects.create(session_id="ks-cart")

    def _in_thread(self, target):
        errors = []

        def run():
            try:
                target()
            except Exception as exc:  # noqa: BLE001 - returned to the caller
                errors.append(exc)
            finally:
                connection.close()

        thread = threading.Thread(target=run)
        thread.start()
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive(), "the probe hung")
        return errors[0] if errors else None

    def _while_held(self, writer, probe):
        """Run ``probe`` while ``writer``'s transaction holds its locks."""
        held, release, errors = threading.Event(), threading.Event(), []

        def hold():
            try:
                with transaction.atomic():
                    writer()
                    held.set()
                    if not release.wait(timeout=60):
                        raise AssertionError("never released")
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)
            finally:
                held.set()
                connection.close()

        thread = threading.Thread(target=hold)
        thread.start()
        try:
            self.assertTrue(held.wait(timeout=30), "the writer never finished")
            self.assertEqual(errors, [])
            probe()
        finally:
            release.set()
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def _assert_child_commits(self, variant):
        def add_line():
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '500ms'")
                CartItem.objects.create(
                    cart=self.cart,
                    product=self.product,
                    variant=variant,
                    quantity=1,
                )

        self.assertIsNone(self._in_thread(add_line))
        self.assertEqual(
            list(self.cart.items.values_list("variant_id", "quantity")),
            [(variant.pk if variant else None, 1)],
        )

    def _assert_refused(self, queryset_factory):
        def lock():
            with transaction.atomic():
                list(queryset_factory())

        error = self._in_thread(lock)
        self.assertIsInstance(error, OperationalError)
        self.assertEqual(error.__cause__.sqlstate, "55P03")

    def _assert_admits_child_and_excludes_writers(self, writer):
        def probe():
            self._assert_child_commits(self.first)
            self._assert_refused(
                lambda: Product.objects.select_for_update(
                    no_key=True, nowait=True
                ).filter(pk=self.product.pk)
            )

        self._while_held(writer, probe)

    def _lapsed_hold(self, variant):
        order = Order.objects.create(user=self.staff, total_amount=Decimal("100.00"))
        StockReservation.objects.create(
            order=order,
            product=self.product,
            variant=variant,
            quantity=1,
            expires_at=timezone.now() - timedelta(minutes=1),
        )

    def _assert_sweep(self, variant):
        def probe():
            self._assert_child_commits(self.first)
            for model, pk in (
                (Product, self.product.pk),
                (ProductVariant, self.first.pk),
            ):
                self._assert_refused(
                    lambda model=model, pk=pk: model.objects.select_for_update(
                        no_key=True, nowait=True
                    ).filter(pk=pk)
                )

        self._while_held(
            lambda: call_command("expire_reservations", verbosity=0), probe
        )
        self.product.refresh_from_db()
        self.product.adjust_stock(
            self.staff, 3, StockMovement.Reason.RESTOCK, variant=variant
        )
        self.assertEqual(
            list(
                StockMovement.objects.order_by("id").values_list(
                    "reason", "delta", "variant_id", "stock_after"
                )
            ),
            [("correction", 0, variant.pk, 10), ("restock", 3, variant.pk, 13)],
        )
        self.assertEqual(StockReservation.objects.get().status, "expired")

    def test_expiry_sweep_of_a_variant_hold(self):
        self._lapsed_hold(self.first)
        self._assert_sweep(self.first)

    def test_expiry_sweep_of_an_unkeyed_hold(self):
        self.second.delete()
        self._lapsed_hold(None)
        self._assert_sweep(self.first)

    def test_variant_bulk_create(self):
        self._assert_admits_child_and_excludes_writers(
            lambda: ProductVariant.objects.bulk_create(
                [
                    ProductVariant(
                        product=self.product,
                        name="Third",
                        sku="KS-THIRD",
                        price=Decimal("1.00"),
                    )
                ]
            )
        )

    def test_variant_queryset_delete(self):
        self._assert_admits_child_and_excludes_writers(
            lambda: ProductVariant.objects.filter(pk=self.second.pk).delete()
        )

    def test_variant_creation(self):
        self._assert_admits_child_and_excludes_writers(
            lambda: ProductVariant.objects.create(
                product=self.product,
                name="Third",
                sku="KS-THIRD",
                price=Decimal("1.00"),
            )
        )

    def test_variant_instance_delete(self):
        self._assert_admits_child_and_excludes_writers(
            lambda: ProductVariant.objects.get(pk=self.second.pk).delete()
        )

    def test_raw_variant_save(self):
        self._assert_admits_child_and_excludes_writers(
            lambda: ProductVariant.objects.get(pk=self.first.pk).save_base(raw=True)
        )

    def test_admin_bulk_delete(self):
        request = RequestFactory().post("/admin/")
        request.user = self.staff
        variant_admin = admin.site._registry[ProductVariant]
        self._assert_admits_child_and_excludes_writers(
            lambda: variant_admin.delete_queryset(
                request, ProductVariant.objects.filter(pk=self.second.pk)
            )
        )

    def test_catalogue_variant_edit_admits_product_but_not_variant_references(self):
        def edit():
            serializer = _ProductWriteSerializer(
                Product.objects.get(pk=self.product.pk),
                data={
                    "variants": [
                        {"name": "First", "price": "100.00", "stock": 10},
                        {"name": "Second", "price": "90.00", "stock": 4},
                    ]
                },
                partial=True,
            )
            serializer.is_valid(raise_exception=True)
            serializer.save()

        def probe():
            self._assert_child_commits(None)
            self._assert_refused(
                lambda: Product.objects.select_for_update(
                    no_key=True, nowait=True
                ).filter(pk=self.product.pk)
            )
            # The reconcile may delete variants, so their lock stays exclusive.
            self._assert_refused(
                lambda: ProductVariant.objects.raw(
                    "SELECT * FROM products_productvariant WHERE id = %s "
                    "FOR KEY SHARE NOWAIT",
                    [self.first.pk],
                )
            )

        self._while_held(edit, probe)
