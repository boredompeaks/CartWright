"""D4/D5 pins: cart mutations retry a deadlock, and exhaustion answers 503.

The retry is the shared ``orders._deadlock.with_deadlock_retries`` around one
cart write unit at a time, so a retried attempt can never replay an effect a
previous attempt committed. The mock pins below prove the wiring and the
exhaustion mapping; the real-thread PG pin proves it against a genuine 40P01
and pins exactly-once application of the adopted quantity.
"""

import logging
import threading
import time
import unittest
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.db import OperationalError, close_old_connections, connection, transaction
from django.test import TransactionTestCase, tag
from django.utils import timezone
from rest_framework.test import APIClient

import cart.views as cart_views
from cart.models import Cart, CartItem
from common.testing import ApiTestCase
from orders.models import Coupon
from products.models import Product, ProductVariant


def _deadlock_error():
    """A driver-shaped 40P01, the only error the retry block absorbs."""
    exc = OperationalError("deadlock detected")
    exc.sqlstate = "40P01"
    return exc


def _deadlocked_once_after_write(real):
    """Wrap ``real`` so its first call writes, then aborts like a 40P01 victim.

    The outer atomic is the aborted transaction: whatever ``real`` wrote is
    rolled back with it, exactly as PostgreSQL rolls back the victim of a
    deadlock. A retry that replayed a committed effect would leave two of it
    behind, which the caller's exactly-once assertion rejects; a missing retry
    wrap lets the error reach the view boundary (503) instead.
    """
    attempts = []

    def flaky(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            with transaction.atomic():
                real(*args, **kwargs)
                raise _deadlock_error()
        return real(*args, **kwargs)

    return flaky, attempts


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
            "/api/v1/store/cart/",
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
                        "/api/v1/store/cart/",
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


@tag("cart")
class CartWriteUnitRetryWiringTests(ApiTestCase):
    """Each retried cart write site is pinned by its own aborted attempt.

    The view wraps seven cart write call sites in ``with_deadlock_retries``
    (the adoption site has its own real-PG pin above). Every test here makes
    the first attempt write and then abort as a 40P01 victim would, so only
    the retry wrap at that site can complete the request -- unwiring it
    answers 503 -- and the final row proves the effect landed exactly once.
    """

    def setUp(self):
        self.user = self.make_user("unit-wiring")
        self.client.force_authenticate(user=self.user)
        self.product = self.make_product(stock=10)
        self.variant_a = self.make_variant(
            product=self.product,
            name="A",
            sku="UW-A",
            price=Decimal("10.00"),
            stock=10,
        )
        self.variant_b = self.make_variant(
            product=self.product,
            name="B",
            sku="UW-B",
            price=Decimal("10.00"),
            stock=10,
        )
        self.cart = Cart.objects.create(user=self.user)
        self.coupon = self.make_coupon(code="WIRE10", discount_value="10")

    def _add(self, variant, quantity=1):
        return self.client.post(
            "/api/v1/store/cart/",
            {
                "product_id": self.product.id,
                "variant_id": variant.id,
                "quantity": quantity,
            },
            format="json",
        )

    def test_new_line_create_site_is_retried(self):
        """views.py:363 -- the plain insert when no line exists yet."""
        flaky, attempts = _deadlocked_once_after_write(cart_views._create_cart_line)

        with mock.patch.object(cart_views, "_create_cart_line", new=flaky):
            res = self._add(self.variant_a, quantity=2)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(attempts), 2)
        lines = CartItem.objects.filter(
            cart=self.cart, product=self.product, variant=self.variant_a
        )
        self.assertEqual(lines.count(), 1)
        self.assertEqual(lines.get().quantity, 2)

    def test_retarget_create_site_is_retried(self):
        """views.py:412 -- the create fallback inside the merge loop.

        A retarget outcome means the unlocked read and the locked row disagreed;
        the view then creates the requested variant's line. The merge is faked
        at exactly that race: it moves the row to the other variant first, so
        the retried insert cannot collide with it.
        """
        line = CartItem.objects.create(
            cart=self.cart, product=self.product, variant=self.variant_a, quantity=1
        )
        flaky, attempts = _deadlocked_once_after_write(cart_views._create_cart_line)

        def retargeting_merge(cart_item, product, variant, explicit_variant, quantity):
            CartItem.objects.filter(pk=cart_item.pk).update(variant=self.variant_b)
            return cart_views._MERGE_RETARGET

        with (
            mock.patch.object(cart_views, "_merge_locked_line", new=retargeting_merge),
            mock.patch.object(cart_views, "_create_cart_line", new=flaky),
        ):
            res = self._add(self.variant_a)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(
            CartItem.objects.filter(pk=line.pk).get().variant_id, self.variant_b.id
        )
        self.assertEqual(
            CartItem.objects.filter(
                cart=self.cart, product=self.product, variant=self.variant_a
            ).count(),
            1,
        )

    def test_locked_merge_site_is_retried(self):
        """views.py:396 -- the locked merge of an existing line."""
        line = CartItem.objects.create(
            cart=self.cart, product=self.product, variant=self.variant_a, quantity=1
        )
        flaky, attempts = _deadlocked_once_after_write(cart_views._merge_locked_line)

        with mock.patch.object(cart_views, "_merge_locked_line", new=flaky):
            res = self._add(self.variant_a, quantity=2)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(attempts), 2)
        line.refresh_from_db()
        self.assertEqual(line.quantity, 3)
        self.assertEqual(CartItem.objects.filter(cart=self.cart).count(), 1)

    def test_delete_site_is_retried(self):
        """views.py:540 -- deleting a cart line.

        Injected before the write, not after: a DELETE clears ``pk`` on the
        in-memory row, so a post-write abort could not be replayed -- and a real
        DELETE has no commit-time lock wait to abort it anyway.
        """
        line = CartItem.objects.create(
            cart=self.cart, product=self.product, variant=self.variant_a, quantity=1
        )
        real = cart_views._delete_cart_line
        attempts = []

        def flaky(cart_item):
            attempts.append(1)
            if len(attempts) == 1:
                raise _deadlock_error()
            return real(cart_item)

        with mock.patch.object(cart_views, "_delete_cart_line", new=flaky):
            res = self.client.delete(f"/api/v1/store/cart/{line.pk}/")

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(attempts), 2)
        self.assertFalse(CartItem.objects.filter(pk=line.pk).exists())

    def test_coupon_clear_site_is_retried(self):
        """views.py:579 -- clearing the cart's coupon."""
        Cart.objects.filter(pk=self.cart.pk).update(coupon=self.coupon)
        flaky, attempts = _deadlocked_once_after_write(cart_views._clear_coupon)

        with mock.patch.object(cart_views, "_clear_coupon", new=flaky):
            res = self.client.delete("/api/v1/store/cart/coupon/")

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(attempts), 2)
        self.assertIsNone(Cart.objects.get(pk=self.cart.pk).coupon_id)


@tag("cart")
@unittest.skipUnless(
    connection.vendor == "postgresql", "real PG deadlock (40P01) proof"
)
class RealCartWriteUnitDeadlockTests(TransactionTestCase):
    """Genuine ABBA deadlocks in the PATCH-save and coupon-apply units.

    Each unit locks its row first and then needs a KEY SHARE on the row its FK
    column points at (the RI check of the UPDATE). An adversary holds that
    referenced row FOR UPDATE and, once the unit is seen waiting on it, asks
    for the unit's row -- a real cycle PG aborts. Only the retry wrap at the
    call site can complete the request, and the final row proves the aborted
    attempt's write was not replayed on top of a committed one.
    """

    def setUp(self):
        self.user = User.objects.create_user(
            "cart-unit-deadlock",
            "cart-unit-deadlock@example.com",
            "S3cure-Passphrase!",
        )
        self.product = Product.objects.create(
            name="Deadlock Fern",
            description="Contended cart product.",
            price=Decimal("10.00"),
            size=50,
            stock=10,
            category="Floral",
        )
        self.variant_a = ProductVariant.objects.create(
            product=self.product,
            name="A",
            sku="UW-REAL-A",
            price=Decimal("10.00"),
            stock=10,
        )
        self.variant_b = ProductVariant.objects.create(
            product=self.product,
            name="B",
            sku="UW-REAL-B",
            price=Decimal("10.00"),
            stock=10,
        )
        self.cart = Cart.objects.create(user=self.user)

    @staticmethod
    def _wait_until_waiting(sut_state, observed, timeout=15):
        """Poll pg_locks until the SUT backend waits on a transaction id."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            pid = sut_state.get("pid")
            if pid is not None:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT COUNT(*) FROM pg_locks WHERE pid = %s "
                        "AND locktype = 'transactionid' AND NOT granted",
                        [pid],
                    )
                    if cursor.fetchone()[0]:
                        observed["saw_sut_wait"] = True
                        return
            time.sleep(0.001)

    @staticmethod
    def _sut_deadlock_timeout(sut_state):
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            sut_state["pid"] = cursor.fetchone()[0]
            # Short timeout: the SUT is the deadlock victim, so its aborted
            # attempt is the one the retry must replay.
            cursor.execute("SET deadlock_timeout = '200ms'")

    def test_real_pg_deadlock_in_patch_save_is_retried_with_absolute_quantity(self):
        line = CartItem.objects.create(
            cart=self.cart, product=self.product, variant=self.variant_a, quantity=1
        )
        variant_locked = threading.Event()
        adversary_state = {}
        sut_state = {}

        def adversary():
            close_old_connections()
            try:
                with transaction.atomic():
                    ProductVariant.objects.select_for_update().get(pk=self.variant_b.pk)
                    variant_locked.set()
                    self._wait_until_waiting(sut_state, adversary_state)
                    CartItem.objects.select_for_update().get(pk=line.pk)
                    adversary_state["line_lock"] = "acquired"
            except Exception as exc:  # noqa: BLE001 - surfaced by assertions
                adversary_state["error"] = repr(exc)
            finally:
                connection.close()

        def sut():
            close_old_connections()
            try:
                self._sut_deadlock_timeout(sut_state)
                client = APIClient()
                client.force_authenticate(user=self.user)
                sut_state["response"] = client.patch(
                    f"/api/v1/store/cart/{line.pk}/",
                    {"quantity": 2, "variant_id": self.variant_b.pk},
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

        self.assertFalse(sut_thread.is_alive(), "PATCH thread hung")
        self.assertFalse(adversary_thread.is_alive(), "adversary thread hung")
        self.assertNotIn("error", sut_state, sut_state)
        self.assertNotIn("error", adversary_state, adversary_state)
        self.assertTrue(adversary_state.get("saw_sut_wait"), adversary_state)
        self.assertEqual(adversary_state.get("line_lock"), "acquired")
        response = sut_state["response"]
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(
            any("deadlocked (attempt 1/3)" in message for message in retry_messages),
            retry_messages,
        )
        line.refresh_from_db()
        self.assertEqual(line.quantity, 2)
        self.assertEqual(line.variant_id, self.variant_b.id)
        self.assertEqual(CartItem.objects.filter(cart=self.cart).count(), 1)

    def test_real_pg_deadlock_in_coupon_apply_is_retried_once(self):
        CartItem.objects.create(
            cart=self.cart, product=self.product, variant=self.variant_a, quantity=1
        )
        coupon = Coupon.objects.create(
            code="ABBA10",
            discount_type="percentage",
            discount_value=Decimal("10.00"),
            minimum_order_amount=Decimal("0.00"),
            active=True,
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
        )
        coupon_locked = threading.Event()
        adversary_state = {}
        sut_state = {}

        def adversary():
            close_old_connections()
            try:
                with transaction.atomic():
                    Coupon.objects.select_for_update().get(pk=coupon.pk)
                    coupon_locked.set()
                    self._wait_until_waiting(sut_state, adversary_state)
                    Cart.objects.select_for_update().get(pk=self.cart.pk)
                    adversary_state["cart_lock"] = "acquired"
            except Exception as exc:  # noqa: BLE001 - surfaced by assertions
                adversary_state["error"] = repr(exc)
            finally:
                connection.close()

        def sut():
            close_old_connections()
            try:
                self._sut_deadlock_timeout(sut_state)
                client = APIClient()
                client.force_authenticate(user=self.user)
                sut_state["response"] = client.post(
                    "/api/v1/store/cart/coupon/", {"code": coupon.code}, format="json"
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
                coupon_locked.wait(timeout=15), "adversary never locked the coupon"
            )
            sut_thread.start()
            sut_thread.join(timeout=60)
            adversary_thread.join(timeout=60)
        finally:
            inventory_logger.removeHandler(handler)

        self.assertFalse(sut_thread.is_alive(), "coupon thread hung")
        self.assertFalse(adversary_thread.is_alive(), "adversary thread hung")
        self.assertNotIn("error", sut_state, sut_state)
        self.assertNotIn("error", adversary_state, adversary_state)
        self.assertTrue(adversary_state.get("saw_sut_wait"), adversary_state)
        self.assertEqual(adversary_state.get("cart_lock"), "acquired")
        response = sut_state["response"]
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(
            any("deadlocked (attempt 1/3)" in message for message in retry_messages),
            retry_messages,
        )
        cart = Cart.objects.get(pk=self.cart.pk)
        self.assertEqual(cart.coupon_id, coupon.pk)
        self.assertEqual(Coupon.objects.get(pk=coupon.pk).used_count, 0)
        self.assertEqual(Cart.objects.count(), 1)
