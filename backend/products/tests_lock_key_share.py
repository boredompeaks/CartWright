"""Product writers must admit the deferred FK's KEY SHARE at COMMIT.

Each case holds one products-side writer's row locks open (its transaction is
not yet committed) and commits a child row from a second connection.
"""

import threading
import time
import unittest
from datetime import timedelta
from decimal import Decimal

from django.contrib import admin
from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.db import OperationalError, connection, transaction
from django.test import RequestFactory, TransactionTestCase, tag
from django.utils import timezone

from cart.models import Cart, CartItem
from common.roles import ROLE_ADMIN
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
        self.staff.groups.add(Group.objects.get_or_create(name=ROLE_ADMIN)[0])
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

    def _commit_line(self, variant, product=None):
        def add_line():
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '500ms'")
                CartItem.objects.create(
                    cart=self.cart,
                    product=product or self.product,
                    variant=variant,
                    quantity=1,
                )

        return self._in_thread(add_line)

    def _assert_line_refused(self, variant, product=None):
        error = self._commit_line(variant, product)
        self.assertIsInstance(error, OperationalError)
        self.assertEqual(error.__cause__.sqlstate, "55P03")

    def _paused_at(self, matches, work, during):
        """Stall ``work`` before its first statement matching ``matches``."""
        reached, resume, errors = threading.Event(), threading.Event(), []

        def stall(execute, sql, params, many, context):
            if not reached.is_set() and matches(sql):
                reached.set()
                resume.wait(timeout=60)
            return execute(sql, params, many, context)

        def run():
            try:
                with connection.execute_wrapper(stall):
                    work()
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)
            finally:
                connection.close()

        thread = threading.Thread(target=run)
        thread.start()
        try:
            self.assertTrue(reached.wait(timeout=30), errors or "never paused")
            during()
        finally:
            resume.set()
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def _wait_for_blocked_backend(self):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
                if cursor.fetchone()[0]:
                    return
            time.sleep(0.01)
        self.fail("the second writer never waited")

    def _blocked_behind(self, holder, waiter):
        """``waiter`` must queue behind ``holder``'s open transaction and finish."""
        errors = []

        def run():
            try:
                waiter()
            except Exception as exc:  # noqa: BLE001 - asserted below
                errors.append(exc)
            finally:
                connection.close()

        thread = threading.Thread(target=run)

        def probe():
            thread.start()
            self._wait_for_blocked_backend()

        self._while_held(holder, probe)
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def _line_in_commit(self, variant):
        """A cart line holding the KEY SHARE locks its COMMIT would take."""

        def write():
            CartItem.objects.create(
                cart=self.cart, product=self.product, variant=variant, quantity=1
            )
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

        return write

    def _edit(self, rows, **data):
        def run():
            serializer = _ProductWriteSerializer(
                Product.objects.get(pk=self.product.pk),
                data={"variants": rows, **data},
                context={"request": self._staff_request()},
                partial=True,
            )
            serializer.is_valid(raise_exception=True)
            with transaction.atomic():
                serializer.save()

        return run

    FIRST = {"name": "First", "price": "100.00", "stock": 10}
    SECOND = {"name": "Second", "price": "100.00", "stock": 4}

    def _staff_request(self):
        request = RequestFactory().post("/admin/")
        request.user = self.staff
        return request

    def _assert_delete_refuses_late_lines(self, delete, table, variant, product=None):
        self._paused_at(
            lambda sql: sql.startswith(f'DELETE FROM "{table}"'),
            delete,
            lambda: self._assert_line_refused(variant, product),
        )
        self.assertFalse(ProductVariant.objects.filter(pk=self.second.pk).exists())
        self.assertFalse(self.cart.items.exists())

    def test_variant_instance_delete_refuses_a_late_line(self):
        self._assert_delete_refuses_late_lines(
            ProductVariant.objects.get(pk=self.second.pk).delete,
            "products_productvariant",
            self.second,
        )

    def test_admin_variant_bulk_delete_refuses_a_late_line(self):
        self._assert_delete_refuses_late_lines(
            lambda: admin.site._registry[ProductVariant].delete_queryset(
                self._staff_request(),
                ProductVariant.objects.filter(pk=self.second.pk),
            ),
            "products_productvariant",
            self.second,
        )

    def test_product_delete_refuses_a_late_line(self):
        self._assert_delete_refuses_late_lines(
            Product.objects.get(pk=self.product.pk).delete,
            "products_productvariant",
            self.second,
        )

    def test_product_delete_refuses_a_late_variantless_line(self):
        # No variant reference: only the product lock can refuse it.
        self._assert_delete_refuses_late_lines(
            Product.objects.get(pk=self.product.pk).delete,
            "products_productvariant",
            None,
        )

    def test_product_delete_refuses_a_late_line_filed_under_another_product(self):
        # The schema does not tie a line's product to its variant's, so only
        # the variant lock can refuse this one.
        other = Product.objects.create(
            name="Other",
            description="d",
            price=Decimal("1.00"),
            size=50,
            category="Floral",
        )
        self._assert_delete_refuses_late_lines(
            Product.objects.get(pk=self.product.pk).delete,
            "products_productvariant",
            self.second,
            other,
        )

    def test_admin_product_bulk_delete_refuses_a_late_line(self):
        self._assert_delete_refuses_late_lines(
            lambda: admin.site._registry[Product].delete_queryset(
                self._staff_request(), Product.objects.filter(pk=self.product.pk)
            ),
            "products_productvariant",
            self.second,
        )

    def test_catalogue_edit_admits_references_to_retained_variants(self):
        def probe():
            self.assertIsNone(self._commit_line(self.first))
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
            self._edit([self.FIRST, {**self.SECOND, "price": "90.00"}]), probe
        )
        self.assertEqual(self.cart.items.get().variant_id, self.first.pk)

    def _assert_second_retired_with_its_line(self):
        self.second.refresh_from_db()
        self.assertFalse(self.second.is_active)
        self.assertEqual(self.cart.items.get().variant_id, self.second.pk)

    def test_edit_keeps_a_line_committed_before_the_doomed_lock(self):
        self._paused_at(
            lambda sql: (
                'FROM "products_productvariant"' in sql and sql.endswith(" FOR UPDATE")
            ),
            self._edit([self.FIRST]),
            lambda: self.assertIsNone(self._commit_line(self.second)),
        )
        self._assert_second_retired_with_its_line()

    def test_edit_waits_for_a_line_in_commit_on_a_doomed_variant(self):
        self._blocked_behind(
            self._line_in_commit(self.second), self._edit([self.FIRST])
        )
        self._assert_second_retired_with_its_line()

    def test_edit_refuses_a_line_after_its_last_reference_check(self):
        checked = []

        def inside_the_delete(sql):
            checked.append('FROM "cart_cartitem"' in sql)
            return any(checked) and "pg_advisory_xact_lock" in sql

        self._paused_at(
            inside_the_delete,
            self._edit([self.FIRST]),
            lambda: self._assert_line_refused(self.second),
        )
        self.assertFalse(ProductVariant.objects.filter(pk=self.second.pk).exists())

    def test_concurrent_edits_of_one_product_queue_without_deadlock(self):
        self._blocked_behind(
            self._edit([self.FIRST, {**self.SECOND, "price": "90.00"}]),
            self._edit([self.FIRST]),
        )
        self.assertEqual(
            list(self.product.variants.values_list("name", flat=True)), ["First"]
        )

    def test_key_changing_edits_still_refuse_references(self):
        for data, first in (
            ({}, {**self.FIRST, "sku": "KS-RENAMED"}),
            ({"slug": "held-rose-renamed"}, self.FIRST),
        ):
            with self.subTest(data=data or "sku"):
                self._while_held(
                    self._edit([first, self.SECOND], **data),
                    lambda: self._assert_line_refused(self.first),
                )

    def test_sku_change_waits_for_a_line_in_commit(self):
        self._blocked_behind(
            self._line_in_commit(self.first),
            self._edit([{**self.FIRST, "sku": "KS-RENAMED"}, self.SECOND]),
        )
        self.first.refresh_from_db()
        self.assertEqual(self.first.sku, "KS-RENAMED")
