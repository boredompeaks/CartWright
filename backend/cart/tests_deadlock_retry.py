"""D4/D5 pins: cart mutations retry a deadlock, and exhaustion answers 503.

The retry is the shared ``orders._deadlock.with_deadlock_retries`` around one
cart write unit at a time, so a retried attempt can never replay an effect a
previous attempt committed. The mock pins below prove the wiring and the
exhaustion mapping; the real-thread PG pin proves it against a genuine 40P01
and pins exactly-once application of the adopted quantity.
"""

import logging
import threading
import unittest
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.db import OperationalError, close_old_connections, connection, transaction
from django.test import TransactionTestCase, tag
from rest_framework.test import APIClient

import cart.views as cart_views
from cart.models import Cart, CartItem
from common.testing import ApiTestCase
from products.models import Product, ProductVariant


@tag("cart")
class CartDeadlockRetryTests(ApiTestCase):
    def setUp(self):
        self.user = self.make_user("cart-deadlock")
        self.client.force_authenticate(user=self.user)
        self.product = self.make_product(stock=10)
        self.variant = ProductVariant.objects.create(
            product=self.product,
            name="A",
            sku="D4-A",
            price=Decimal("10.00"),
            stock=10,
        )
        self.cart = Cart.objects.create(user=self.user)
        self.line = CartItem.objects.create(
            cart=self.cart, product=self.product, variant=None, quantity=2
        )

    def _add(self, quantity=1):
        return self.client.post(
            "/api/cart/",
            {
                "product_id": self.product.id,
                "variant_id": self.variant.id,
                "quantity": quantity,
            },
            format="json",
        )

    def test_deadlock_once_is_retried_and_the_adoption_applies_once(self):
        real = cart_views._adopt_locked_line
        attempts = []

        def flaky(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise OperationalError("deadlock detected (40P01)")
            return real(*args, **kwargs)

        with mock.patch.object(cart_views, "_adopt_locked_line", side_effect=flaky):
            res = self._add()
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(attempts), 2)
        line = CartItem.objects.get(pk=self.line.pk)
        self.assertEqual(line.variant_id, self.variant.id)
        self.assertEqual(line.quantity, 3)

    def test_non_deadlock_operational_error_is_not_retried(self):
        attempts = []

        def refused(*args, **kwargs):
            attempts.append(1)
            raise OperationalError("connection refused")

        with mock.patch.object(cart_views, "_adopt_locked_line", side_effect=refused):
            with self.assertRaises(OperationalError):
                self._add()
        self.assertEqual(len(attempts), 1)
        line = CartItem.objects.get(pk=self.line.pk)
        self.assertIsNone(line.variant_id)
        self.assertEqual(line.quantity, 2)

    def test_exhaustion_answers_503_with_retry_after_and_no_partial_write(self):
        attempts = []

        def always_deadlocked(*args, **kwargs):
            attempts.append(1)
            raise OperationalError("deadlock detected (40P01)")

        with mock.patch.object(
            cart_views, "_adopt_locked_line", side_effect=always_deadlocked
        ):
            with self.assertLogs("orders.inventory", level="ERROR") as logs:
                res = self._add()
        self.assertEqual(res.status_code, 503, res.data)
        self.assertEqual(res.headers.get("Retry-After"), "1")
        self.assertEqual(len(attempts), 3)
        self.assertTrue(any("exhausted" in line for line in logs.output))
        line = CartItem.objects.get(pk=self.line.pk)
        self.assertIsNone(line.variant_id)
        self.assertEqual(line.quantity, 2)


@tag("cart")
class CartMergeWriteUnitTests(ApiTestCase):
    """The locked merge unit gates and applies against the locked row only."""

    def setUp(self):
        self.product = self.make_product(stock=10)
        self.variant = self.product.variants.get()
        self.cart = Cart.objects.create(user=self.make_user("merge-unit"))
        self.line = CartItem.objects.create(
            cart=self.cart,
            product=self.product,
            variant=self.variant,
            quantity=1,
        )

    def _merge(self, quantity, explicit=False):
        return cart_views._merge_locked_line(
            self.line, self.product, self.variant, explicit, quantity
        )

    def test_successful_merge_increments_the_locked_row(self):
        self.assertEqual(self._merge(2), cart_views._MERGE_APPLIED)
        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, 3)

    def test_same_variant_is_merged_not_retargeted(self):
        self.assertEqual(self._merge(1, explicit=True), cart_views._MERGE_APPLIED)

    def test_exact_stock_boundary_is_allowed(self):
        self.variant.stock = 3
        self.variant.save(update_fields=["stock"])
        self.assertEqual(self._merge(2), cart_views._MERGE_APPLIED)
        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, 3)

    def test_over_stock_refusal_is_a_400_with_the_stock_error(self):
        self.variant.stock = 2
        self.variant.save(update_fields=["stock"])
        refusal = self._merge(2)
        self.assertEqual(refusal.status_code, 400)
        self.assertEqual(refusal.data["error"], "Not enough stock")

    def test_deleted_line_is_reported_missing(self):
        CartItem.objects.filter(pk=self.line.pk).delete()
        self.assertEqual(self._merge(1), cart_views._MERGE_MISSING)


@tag("cart")
@unittest.skipUnless(
    connection.vendor == "postgresql", "real PG deadlock (40P01) proof"
)
class RealCartDeadlockRetryTests(TransactionTestCase):
    """A genuine two-transaction deadlock in the adoption unit, retried once.

    The adversary holds the variant row the adoption's deferred FK check needs
    at COMMIT, then asks for the cart-item row the adoption holds. The SUT
    session's short ``deadlock_timeout`` makes it the victim PG aborts; only
    the retry wrap around the unit can complete the request. Exactly one
    quantity increment must survive, which a replay of the committed-first
    attempt could not promise.
    """

    def setUp(self):
        self.user = User.objects.create_user(
            "cart-real-deadlock", "cart-real-deadlock@example.com", "S3cure-Passphrase!"
        )
        self.product = Product.objects.create(
            name="Deadlock Rose",
            description="Contended cart product.",
            price=Decimal("10.00"),
            size=50,
            stock=10,
            category="Floral",
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            name="A",
            sku="D4-REAL-A",
            price=Decimal("10.00"),
            stock=10,
        )
        self.cart = Cart.objects.create(user=self.user)
        self.line = CartItem.objects.create(
            cart=self.cart, product=self.product, variant=None, quantity=2
        )

    def test_real_pg_deadlock_in_adoption_is_retried_with_one_effect(self):
        variant_locked = threading.Event()
        adoption_locked = threading.Event()
        adversary_state = {}
        sut_state = {}

        def adversary():
            close_old_connections()
            try:
                with transaction.atomic():
                    ProductVariant.objects.select_for_update().get(pk=self.variant.pk)
                    variant_locked.set()
                    if not adoption_locked.wait(timeout=15):
                        raise RuntimeError("adoption never locked the cart line")
                    CartItem.objects.select_for_update().get(pk=self.line.pk)
                    adversary_state["line_lock"] = "acquired"
            except Exception as exc:  # noqa: BLE001 - surfaced by assertions
                adversary_state["error"] = repr(exc)
            finally:
                connection.close()

        def adoption_wrapper(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if (
                not adoption_locked.is_set()
                and "cart_cartitem" in sql
                and "FOR UPDATE" in sql.upper()
            ):
                adoption_locked.set()
            return result

        def sut():
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    sut_state["pid"] = cursor.fetchone()[0]
                    cursor.execute("SET deadlock_timeout = '200ms'")
                client = APIClient()
                client.force_authenticate(user=self.user)
                with connection.execute_wrapper(adoption_wrapper):
                    sut_state["response"] = client.post(
                        "/api/cart/",
                        {
                            "product_id": self.product.id,
                            "variant_id": self.variant.id,
                            "quantity": 1,
                        },
                        format="json",
                    )
            except Exception as exc:  # noqa: BLE001 - surfaced by assertions
                sut_state["error"] = repr(exc)
            finally:
                connection.close()

        retry_messages = []

        class _RetryLog(logging.Handler):
            def emit(self, record):
                retry_messages.append(record.getMessage())

        inventory_logger = logging.getLogger("orders.inventory")
        handler = _RetryLog(level=logging.INFO)
        inventory_logger.addHandler(handler)
        adversary_thread = threading.Thread(target=adversary, name="adversary")
        sut_thread = threading.Thread(target=sut, name="sut")
        try:
            adversary_thread.start()
            self.assertTrue(
                variant_locked.wait(timeout=15), "adversary never locked the variant"
            )
            sut_thread.start()
            sut_thread.join(timeout=60)
            adversary_thread.join(timeout=60)
        finally:
            inventory_logger.removeHandler(handler)

        self.assertFalse(sut_thread.is_alive(), "cart add thread hung")
        self.assertFalse(adversary_thread.is_alive(), "adversary thread hung")
        self.assertNotIn("error", sut_state, sut_state)
        self.assertNotIn("error", adversary_state, adversary_state)
        self.assertEqual(adversary_state.get("line_lock"), "acquired")
        response = sut_state["response"]
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(
            any("deadlocked (attempt 1/3)" in message for message in retry_messages),
            retry_messages,
        )
        line = CartItem.objects.get(pk=self.line.pk)
        self.assertEqual(line.variant_id, self.variant.id)
        self.assertEqual(line.quantity, 3)
