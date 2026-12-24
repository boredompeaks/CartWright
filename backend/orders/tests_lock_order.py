"""Lock-order pin: checkout and capture must not invert the user and stock rows.

Django creates every PostgreSQL foreign key as DEFERRABLE INITIALLY DEFERRED,
so the FK checks for a capture's actor-bearing audit rows run at COMMIT, after
the capture has locked the order and product rows. A checkout holds the user
row (its idempotency writers serialize on it) while it asks for those same
product rows: the ABBA cycle UAT commerce-capacity hit
(deadlock-payment-investigation-20261217.md, D1).

The canonical order is documented in ``docs/conventions.md`` ("Lock order"):
User -> Cart -> Order -> cart items -> Product -> ProductVariant -> Coupon ->
Shipping. This pin drives the real checkout and payment verify views in two
threads on one PostgreSQL database with the same buyer, and holds the capture
transaction open briefly after its order lock so the checkout reaches the
product lock first. Every 40P01 the database reports is counted below the view
retries, so a deadlock absorbed by a retry still fails the pin. The pre-fix
tree records deadlocks here; the fixed tree records none.
"""

import itertools
import threading
import time
import unittest
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import razorpay
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import OperationalError, close_old_connections, connection, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.utils import CursorWrapper
from django.test import RequestFactory, TransactionTestCase, tag
from django.utils import timezone
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from orders.locking import lock_user
from orders.models import Coupon, Order
from orders.views import checkout as checkout_module
from orders.views import payment as payment_module
from products.models import Product, ProductVariant
from shipping.models import ShippingMethod
from shipping.pricing import quote_shipping

HOT_STOCK = 1_000_000
HOLD_SECONDS = 1.5


class _DeadlockCounter:
    """Count PostgreSQL deadlocks (40P01) seen by any thread's cursor."""

    def __init__(self):
        self._lock = threading.Lock()
        self.total = 0

    def record(self):
        with self._lock:
            self.total += 1


def _is_deadlock(exc):
    pgcode = getattr(exc, "pgcode", None) or getattr(
        getattr(exc, "__cause__", None), "pgcode", None
    )
    return pgcode == "40P01" or "deadlock detected" in str(exc).lower()


class _Gateway:
    """Thread-safe fake gateway ids bound to their orders."""

    def __init__(self):
        self._lock = threading.Lock()
        self._counter = itertools.count(1)

    def create(self, *args, **kwargs):
        with self._lock:
            n = next(self._counter)
        return {"id": f"order_LO{n:06d}"}

    def fetch(self, payment_id, timeout=None):
        gateway_id = payment_id.removeprefix("pay_")
        order = Order.objects.get(razorpay_order_id=gateway_id)
        from common.money import to_minor_units

        return {
            "id": payment_id,
            "order_id": gateway_id,
            "amount": to_minor_units(order.total_amount, order.currency),
            "currency": order.currency,
            "status": "captured",
        }


@tag("orders")
@unittest.skipUnless(connection.vendor == "postgresql", "real PG lock-order proof")
class LockOrderDeadlockTests(TransactionTestCase):
    def setUp(self):
        call_command("seed_shipping_methods", verbosity=0)
        self.product = Product.objects.create(
            name="Hot Rose",
            description="The one contended SKU.",
            price=Decimal("100.00"),
            size=50,
            stock=HOT_STOCK,
            category="Floral",
        )
        self.variant = ProductVariant.objects.create(
            product=self.product,
            name="Default",
            sku="HOT-LO-0001",
            price=self.product.price,
            stock=HOT_STOCK,
        )
        self.buyer = User.objects.create_user(
            "lo-buyer", "lo-buyer@example.com", "S3cure-Passphrase!"
        )
        self.gateway = _Gateway()
        self.responses = {}
        self._responses_lock = threading.Lock()

    def _record(self, key, value):
        with self._responses_lock:
            self.responses[key] = getattr(value, "status_code", value)

    def _payload(self):
        return {
            "full_name": "Lock Order Buyer",
            "phone": "9876543210",
            "address": "12 Rose Lane",
            "city": "Mumbai",
            "state": "Maharashtra",
            "pincode": "400001",
            "payment_method": "prepaid",
        }

    def _mint_verifiable_order(self):
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        added = client.post(
            "/api/v1/store/cart/",
            {"product_id": self.product.id, "quantity": 1},
            format="json",
        )
        self.assertEqual(added.status_code, 201, added.data)
        placed = client.post(
            "/api/v1/store/orders/checkout/",
            self._payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
        )
        self.assertEqual(placed.status_code, 201, placed.data)
        order_id = placed.json()["id"]
        with mock.patch.object(razorpay, "Client") as client_cls:
            client_cls.return_value.order.create.side_effect = self.gateway.create
            intent = client.post(
                "/api/v1/store/orders/payment/", {"order_id": order_id}, format="json"
            )
        self.assertEqual(intent.status_code, 200, intent.data)
        gateway_order_id = intent.json()["razorpay_order_id"]
        return order_id, gateway_order_id, f"pay_{gateway_order_id}"

    def _count_deadlocks(self):
        counter = _DeadlockCounter()
        original_execute = CursorWrapper.execute
        original_executemany = CursorWrapper.executemany

        def execute(wrapper, sql, params=None):
            try:
                return original_execute(wrapper, sql, params)
            except OperationalError as exc:
                if _is_deadlock(exc):
                    counter.record()
                raise

        def executemany(wrapper, sql, param_list):
            try:
                return original_executemany(wrapper, sql, param_list)
            except OperationalError as exc:
                if _is_deadlock(exc):
                    counter.record()
                raise

        original_commit = BaseDatabaseWrapper.commit

        def commit(wrapper):
            # A deadlock can be detected while COMMIT runs the deferred FK
            # triggers; that error never passes through a cursor.
            try:
                return original_commit(wrapper)
            except OperationalError as exc:
                if _is_deadlock(exc):
                    counter.record()
                raise

        return (
            counter,
            mock.patch.object(CursorWrapper, "execute", execute),
            mock.patch.object(CursorWrapper, "executemany", executemany),
            mock.patch.object(BaseDatabaseWrapper, "commit", commit),
        )

    def _join(self, threads):
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
        self.assertFalse([t for t in threads if t.is_alive()], "a pin thread hung")

    def test_checkout_and_capture_take_the_user_row_in_the_same_order(self):
        order_id, gateway_order_id, payment_id = self._mint_verifiable_order()

        verify_client = APIClient()
        verify_client.force_authenticate(user=self.buyer)
        checkout_client = APIClient()
        checkout_client.force_authenticate(user=self.buyer)

        order_locked = threading.Event()
        start = threading.Barrier(2)
        real_sale = payment_module.commit_order_sale

        def hold_then_sale(order, **kwargs):
            # The wrapper runs once the capture holds its order (and, pre-fix,
            # the product). Holding the transaction open lets the checkout take
            # the user row and reach the product lock first.
            order_locked.set()
            time.sleep(HOLD_SECONDS)
            return real_sale(order, **kwargs)

        def verify_worker():
            try:
                close_old_connections()
                start.wait(timeout=30)
                response = verify_client.post(
                    "/api/v1/store/orders/payment/verify/",
                    {
                        "order_id": order_id,
                        "razorpay_order_id": gateway_order_id,
                        "razorpay_payment_id": payment_id,
                        "razorpay_signature": "sig",
                    },
                    format="json",
                )
                self._record("verify", response)
            except Exception as exc:  # noqa: BLE001 - the deadlock itself
                self._record("verify", type(exc).__name__)
            finally:
                connection.close()

        def checkout_worker():
            try:
                close_old_connections()
                start.wait(timeout=30)
                order_locked.wait(timeout=30)
                response = checkout_client.post(
                    "/api/v1/store/orders/checkout/",
                    self._payload(),
                    format="json",
                    HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
                )
                self._record("checkout", response)
            except Exception as exc:  # noqa: BLE001 - the deadlock itself
                self._record("checkout", type(exc).__name__)
            finally:
                connection.close()

        counter, execute_patch, executemany_patch, commit_patch = (
            self._count_deadlocks()
        )
        with (
            mock.patch.object(razorpay, "Client") as client_cls,
            execute_patch,
            executemany_patch,
            commit_patch,
            mock.patch.object(payment_module, "commit_order_sale", hold_then_sale),
        ):
            gateway = client_cls.return_value
            gateway.utility.verify_payment_signature.return_value = None
            gateway.payment.fetch.side_effect = self.gateway.fetch
            started = time.monotonic()
            self._join(
                [
                    threading.Thread(target=verify_worker),
                    threading.Thread(target=checkout_worker),
                ]
            )
            elapsed = time.monotonic() - started

        print(f"\nLOCK_ORDER elapsed={elapsed:.1f}s responses={self.responses}")
        self.assertEqual(counter.total, 0, "PostgreSQL reported a deadlock")
        self.assertEqual(self.responses.get("verify"), 200)

    def _attempt_in_thread(self, attempt):
        """Run ``attempt(outcome)`` on its own connection; return its outcome."""
        outcome = {}

        def runner():
            try:
                close_old_connections()
                attempt(outcome)
            except Exception as exc:  # noqa: BLE001 - the refusal is the result
                outcome["error"] = exc
            finally:
                connection.close()

        thread = threading.Thread(target=runner)
        thread.start()
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive(), "the lock attempt hung")
        return outcome

    def test_user_lock_admits_key_share_and_still_serializes_writers(self):
        """The user lock is FOR NO KEY UPDATE, never a plain FOR UPDATE.

        A capture's deferred FK checks take KEY SHARE on the user row at
        COMMIT while a checkout holds it: under FOR UPDATE that is the ABBA
        cycle D1 describes (the probe records a deadlock), under NO KEY
        UPDATE KEY SHARE passes. The same lock must still serialize the
        idempotency writers, so a second NO KEY UPDATE is refused.
        """

        def key_share(outcome):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT id FROM auth_user WHERE id = %s FOR KEY SHARE NOWAIT",
                        [self.buyer.pk],
                    )
                    outcome["rows"] = cursor.fetchall()

        def second_writer(outcome):
            with transaction.atomic():
                User.objects.select_for_update(no_key=True, nowait=True).get(
                    pk=self.buyer.pk
                )
                outcome["locked"] = True

        with transaction.atomic():
            lock_user(self.buyer)
            admitted = self._attempt_in_thread(key_share)
            refused = self._attempt_in_thread(second_writer)

        self.assertNotIn("error", admitted, admitted.get("error"))
        self.assertEqual(admitted.get("rows"), [(self.buyer.pk,)])
        self.assertNotIn(
            "locked", refused, "a second writer must not pass the user lock"
        )
        self.assertIn("error", refused)

    def test_checkout_locks_rows_in_canonical_order(self):
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)
        coupon = Coupon.objects.create(
            code="LOCKORDER",
            discount_type="percentage",
            discount_value=Decimal("10"),
            minimum_order_amount=Decimal("0"),
            active=True,
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
            usage_limit=10,
            used_count=0,
        )
        payload = {**self._payload(), "coupon_code": coupon.code}

        statements = []

        def capture(execute, sql, params, many, context):
            statements.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(capture):
            response = client.post(
                "/api/v1/store/orders/checkout/",
                payload,
                format="json",
                HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
            )
        self.assertEqual(response.status_code, 201, response.data)

        def first_lock(fragment, mode):
            return next(
                index
                for index, sql in enumerate(statements)
                if fragment in sql and mode in sql
            )

        product_lock = first_lock('FROM "products_products"', "FOR NO KEY UPDATE")
        variant_lock = first_lock('FROM "products_productvariant"', "FOR NO KEY UPDATE")
        coupon_lock = first_lock('FROM "orders_coupon"', "FOR UPDATE")
        shipping_lock = first_lock('FROM "shipping_shippingrate"', "FOR UPDATE")
        self.assertLess(product_lock, variant_lock, "products before variants")
        self.assertLess(variant_lock, coupon_lock, "stock before coupon")
        self.assertLess(coupon_lock, shipping_lock, "coupon before shipping")

    def test_shipping_quote_locks_only_the_rate_row(self):
        method = ShippingMethod.objects.filter(is_active=True).first()
        self.assertIsNotNone(method)
        outcome = {}
        ready = threading.Event()
        attempt = threading.Event()

        def method_locker():
            try:
                close_old_connections()
                with transaction.atomic():
                    ready.set()
                    attempt.wait(timeout=30)
                    ShippingMethod.objects.select_for_update(nowait=True).get(
                        pk=method.pk
                    )
                    outcome["locked"] = True
            except Exception as exc:  # noqa: BLE001 - a lock refusal is the failure
                outcome["error"] = exc
            finally:
                connection.close()

        thread = threading.Thread(target=method_locker)
        thread.start()
        try:
            self.assertTrue(ready.wait(timeout=30))
            with transaction.atomic():
                quote_shipping(
                    region="Maharashtra",
                    postal_code="400001",
                    merchandise_total=Decimal("100.00"),
                    lock=True,
                )
                attempt.set()
                thread.join(timeout=30)
        finally:
            attempt.set()
            thread.join(timeout=30)
        self.assertNotIn("error", outcome, outcome.get("error"))
        self.assertTrue(outcome.get("locked"))

    def test_cart_cleared_while_waiting_is_re_resolved_not_ordered(self):
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)

        real_lock = checkout_module.lock_user

        def clear_then_lock(user):
            # Stands in for a capture that committed while this checkout was
            # waiting: the pre-lock snapshot is stale by the time it proceeds.
            CartItem.objects.filter(cart__user=user).delete()
            return real_lock(user)

        with mock.patch.object(checkout_module, "lock_user", clear_then_lock):
            response = client.post(
                "/api/v1/store/orders/checkout/",
                self._payload(),
                format="json",
                HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
            )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data["error"], "Cart is empty")
        self.assertEqual(Order.objects.filter(user=self.buyer).count(), 0)

    def test_same_key_replay_survives_a_cart_emptied_while_waiting(self):
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)
        key = uuid.uuid4().hex
        first = client.post(
            "/api/v1/store/orders/checkout/",
            self._payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )
        self.assertEqual(first.status_code, 201, first.data)
        order_id = first.json()["id"]

        # A fresh line makes the pre-lock snapshot non-empty; the lock hook
        # then clears it, standing in for the capture that settles this key.
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)
        real_lock = checkout_module.lock_user

        def clear_then_lock(user):
            CartItem.objects.filter(cart__user=user).delete()
            return real_lock(user)

        with mock.patch.object(checkout_module, "lock_user", clear_then_lock):
            replay = client.post(
                "/api/v1/store/orders/checkout/",
                self._payload(),
                format="json",
                HTTP_IDEMPOTENCY_KEY=key,
            )
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.json()["id"], order_id)

    def test_refused_capture_keeps_the_session_cart(self):
        order_id, gateway_order_id, payment_id = self._mint_verifiable_order()
        Product.objects.filter(pk=self.product.pk).update(stock=0)
        ProductVariant.objects.filter(product=self.product).update(stock=0)
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        with mock.patch.object(razorpay, "Client") as client_cls:
            gateway = client_cls.return_value
            gateway.utility.verify_payment_signature.return_value = None
            gateway.payment.fetch.side_effect = self.gateway.fetch
            response = client.post(
                "/api/v1/store/orders/payment/verify/",
                {
                    "order_id": order_id,
                    "razorpay_order_id": gateway_order_id,
                    "razorpay_payment_id": payment_id,
                    "razorpay_signature": "sig",
                },
                format="json",
            )
        self.assertEqual(response.status_code, 409, response.data)
        self.assertTrue(
            CartItem.objects.filter(cart__user=self.buyer).exists(),
            "a refused capture must roll its cart cleanup back",
        )

    def test_session_cleanup_skips_the_cart_already_linked_to_the_order(self):
        order = Order.objects.create(
            user=self.buyer,
            order_number="LO-SESSION-1",
            full_name="Lock Order Buyer",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("100.00"),
        )
        linked = Cart.objects.create(session_id="linked-session", order=order)
        linked_line = CartItem.objects.create(
            cart=linked, product=self.product, quantity=1
        )
        request = SimpleNamespace(session=SimpleNamespace(session_key="linked-session"))
        payment_module._clear_session_cart(request, order, [self.product.id])
        self.assertTrue(
            CartItem.objects.filter(pk=linked_line.pk).exists(),
            "the sale's own linked-cart cleanup owns these rows",
        )

        other = Cart.objects.create(session_id="other-session")
        other_line = CartItem.objects.create(
            cart=other, product=self.product, quantity=1
        )
        other_request = SimpleNamespace(
            session=SimpleNamespace(session_key="other-session")
        )
        payment_module._clear_session_cart(other_request, order, [self.product.id])
        self.assertFalse(CartItem.objects.filter(pk=other_line.pk).exists())

    def test_session_cleanup_is_inside_the_sale_retry(self):
        order = object()
        request = SimpleNamespace(session=SimpleNamespace(session_key=""))
        clears, attempts = [], []

        def counting_clear(*args, **kwargs):
            clears.append(1)

        def flaky_sale(locked_order):
            attempts.append(1)
            if len(attempts) == 1:
                raise OperationalError("deadlock detected (40P01)")

        with (
            mock.patch.object(payment_module, "_clear_session_cart", counting_clear),
            mock.patch.object(payment_module, "commit_order_sale", flaky_sale),
        ):
            payment_module.with_deadlock_retries(
                payment_module._commit_sale_and_clear_session_cart, request, order, []
            )
        self.assertEqual(len(attempts), 2)
        self.assertEqual(
            len(clears),
            2,
            "a deadlocked attempt must release its cart locks before the retry",
        )

    def test_verify_retries_the_cleanup_and_sale_as_one_unit(self):
        order_id, gateway_order_id, payment_id = self._mint_verifiable_order()
        retried = []
        real_retry = payment_module.with_deadlock_retries

        def spy(fn, /, *args, **kwargs):
            retried.append(fn)
            return real_retry(fn, *args, **kwargs)

        client = APIClient()
        client.force_authenticate(user=self.buyer)
        with (
            mock.patch.object(payment_module, "with_deadlock_retries", spy),
            mock.patch.object(razorpay, "Client") as client_cls,
        ):
            client_cls.return_value.utility.verify_payment_signature.return_value = None
            client_cls.return_value.payment.fetch.side_effect = self.gateway.fetch
            response = client.post(
                "/api/v1/store/orders/payment/verify/",
                {
                    "order_id": order_id,
                    "razorpay_order_id": gateway_order_id,
                    "razorpay_payment_id": payment_id,
                    "razorpay_signature": "sig",
                },
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(retried, [payment_module._commit_sale_and_clear_session_cart])

    def test_guest_same_key_replay_survives_a_cart_emptied_while_waiting(self):
        client = APIClient()
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)
        key = uuid.uuid4().hex
        payload = {**self._payload(), "guest_email": "guest-lock@example.com"}
        first = client.post(
            "/api/v1/store/orders/checkout/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )
        self.assertEqual(first.status_code, 201, first.data)
        order_id = first.json()["id"]
        session_key = client.session.session_key

        real_lock = checkout_module.lock_user

        def clear_then_lock(user):
            CartItem.objects.filter(cart__session_id=session_key).delete()
            return real_lock(user)

        with mock.patch.object(checkout_module, "lock_user", clear_then_lock):
            replay = client.post(
                "/api/v1/store/orders/checkout/",
                payload,
                format="json",
                HTTP_IDEMPOTENCY_KEY=key,
            )
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.json()["id"], order_id)
        self.assertEqual(Order.objects.filter(user__isnull=True).count(), 1)

    def test_capture_between_snapshot_and_probe_cannot_mint_an_order(self):
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)
        real_probe = checkout_module._find_duplicate_pending_order

        def settle_then_probe(*args, **kwargs):
            CartItem.objects.filter(cart__user=self.buyer).delete()
            return real_probe(*args, **kwargs)

        with mock.patch.object(
            checkout_module, "_find_duplicate_pending_order", settle_then_probe
        ):
            response = client.post(
                "/api/v1/store/orders/checkout/",
                self._payload(),
                format="json",
                HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
            )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data["error"], "Cart is empty")
        self.assertEqual(Order.objects.filter(user=self.buyer).count(), 0)

    def test_stale_replay_locks_user_before_cart(self):
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)
        key = uuid.uuid4().hex
        first = client.post(
            "/api/v1/store/orders/checkout/",
            self._payload(),
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )
        self.assertEqual(first.status_code, 201, first.data)

        statements = []

        def capture(execute, sql, params, many, context):
            statements.append(sql)
            return execute(sql, params, many, context)

        real_replay = checkout_module._replay_stale_cart

        def capturing_replay(*args, **kwargs):
            with connection.execute_wrapper(capture):
                return real_replay(*args, **kwargs)

        real_lock = checkout_module.lock_user

        def clear_then_lock(user):
            CartItem.objects.filter(cart__user=user).delete()
            return real_lock(user)

        with (
            mock.patch.object(checkout_module, "_replay_stale_cart", capturing_replay),
            mock.patch.object(checkout_module, "lock_user", clear_then_lock),
        ):
            replay = client.post(
                "/api/v1/store/orders/checkout/",
                self._payload(),
                format="json",
                HTTP_IDEMPOTENCY_KEY=key,
            )
        self.assertEqual(replay.status_code, 200, replay.data)

        def first_lock(fragment):
            return next(
                index
                for index, sql in enumerate(statements)
                if fragment in sql
                and ("FOR UPDATE" in sql or "FOR NO KEY UPDATE" in sql)
            )

        self.assertLess(
            first_lock('FROM "auth_user"'),
            first_lock('FROM "cart_cart"'),
            "the stale replay must take the user row before the cart row",
        )

    def test_stale_replay_proves_guest_ownership_from_the_locked_cart(self):
        client = APIClient()
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)
        key = uuid.uuid4().hex
        email = "guest-locked@example.com"
        payload = {**self._payload(), "guest_email": email}
        first = client.post(
            "/api/v1/store/orders/checkout/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )
        self.assertEqual(first.status_code, 201, first.data)
        order_id = first.json()["id"]
        cart = Cart.objects.get(order_id=order_id)
        cart_items = list(cart.items.select_related("product", "variant"))

        # Isolate the cart-binding proof: no token, no session-placed ids.
        # Hold the SessionStore once - each client.session access builds a
        # fresh store, so clearing through two accesses would be a no-op.
        session = client.session
        session[checkout_module.GUEST_ORDER_SESSION_KEY] = []
        session[checkout_module.GUEST_ORDER_EMAILS_SESSION_KEY] = {}
        session.save()
        self.assertEqual(
            list(session.get(checkout_module.GUEST_ORDER_SESSION_KEY, [])), []
        )
        self.assertEqual(
            dict(session.get(checkout_module.GUEST_ORDER_EMAILS_SESSION_KEY, {})), {}
        )
        stale_cart = Cart.objects.get(pk=cart.pk)
        stale_cart.order_id = None
        request = RequestFactory().post(
            "/api/v1/store/orders/checkout/",
            data=payload,
            content_type="application/json",
        )
        request.session = session

        replay = checkout_module._replay_stale_cart(
            request,
            None,
            {"user__isnull": True, "guest_email": email},
            key,
            stale_cart,
            cart_items,
            None,
            payload,
        )
        self.assertIsNotNone(replay)
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], order_id)

    def _delete_cart_in_thread(self, cart_id):
        def merge():
            close_old_connections()
            Cart.objects.filter(pk=cart_id).delete()
            connection.close()

        thread = threading.Thread(target=merge)
        thread.start()
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive(), "the cart deletion hung")

    def _stale_replay_with_deleted_cart(self, cart_id, real_lock):
        def clear_then_lock(user):
            CartItem.objects.filter(cart_id=cart_id).delete()
            return real_lock(user)

        real_replay = checkout_module._replay_stale_cart

        def merge_then_replay(*args, **kwargs):
            self._delete_cart_in_thread(cart_id)
            return real_replay(*args, **kwargs)

        return (
            mock.patch.object(checkout_module, "lock_user", clear_then_lock),
            mock.patch.object(checkout_module, "_replay_stale_cart", merge_then_replay),
        )

    def test_sign_in_merge_deleting_the_cart_between_detection_and_replay(self):
        client = APIClient()
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)
        key = uuid.uuid4().hex
        payload = {**self._payload(), "guest_email": "guest-merge@example.com"}
        first = client.post(
            "/api/v1/store/orders/checkout/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )
        self.assertEqual(first.status_code, 201, first.data)
        order_id = first.json()["id"]
        cart_id = Cart.objects.get(order_id=order_id).pk
        lock_patch, replay_patch = self._stale_replay_with_deleted_cart(
            cart_id, checkout_module.lock_user
        )

        with lock_patch, replay_patch:
            replay = client.post(
                "/api/v1/store/orders/checkout/",
                payload,
                format="json",
                HTTP_IDEMPOTENCY_KEY=key,
            )
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.json()["id"], order_id)

    def test_sign_in_merge_deleting_the_cart_without_a_replay_is_empty_cart(self):
        client = APIClient()
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)
        cart_id = Cart.objects.get(session_id=client.session.session_key).pk
        lock_patch, replay_patch = self._stale_replay_with_deleted_cart(
            cart_id, checkout_module.lock_user
        )

        with lock_patch, replay_patch:
            response = client.post(
                "/api/v1/store/orders/checkout/",
                {**self._payload(), "guest_email": "guest-empty@example.com"},
                format="json",
                HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
            )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data["error"], "Cart is empty")

    def _wait_until_backend_waits(self, backend_pid, timeout=30):
        """Block until ``backend_pid`` is waiting on a lock, then return."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_locks WHERE pid = %s AND NOT granted",
                    [backend_pid],
                )
                if cursor.fetchone()[0]:
                    return
            time.sleep(0.01)
        self.fail("the checkout never waited on the cart row")

    def test_coupon_applied_while_checkout_waits_is_not_dropped(self):
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)
        cart = Cart.objects.get(user=self.buyer)
        coupon = Coupon.objects.create(
            code="WAITCOUPON",
            discount_type="percentage",
            discount_value=Decimal("10"),
            minimum_order_amount=Decimal("0"),
            active=True,
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
            usage_limit=10,
            used_count=0,
        )
        responses = {}
        started = threading.Event()

        def checkout_worker():
            try:
                close_old_connections()
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    responses["pid"] = cursor.fetchone()[0]
                started.set()
                responses["checkout"] = client.post(
                    "/api/v1/store/orders/checkout/",
                    self._payload(),
                    format="json",
                    HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
                )
            except Exception as exc:  # noqa: BLE001 - recorded and asserted below
                responses["checkout"] = exc
            finally:
                connection.close()

        with transaction.atomic():
            locked = Cart.objects.select_for_update().get(pk=cart.pk)
            thread = threading.Thread(target=checkout_worker)
            thread.start()
            self.assertTrue(started.wait(timeout=30))
            self._wait_until_backend_waits(responses["pid"])
            # The coupon writer takes this same row lock (cart.views.cart_coupon),
            # so this is the state checkout meets when it finally gets the row.
            locked.coupon = coupon
            locked.save(update_fields=["coupon"])
        thread.join(timeout=120)
        self.assertFalse(thread.is_alive(), "the checkout thread hung")
        response = responses.get("checkout")
        self.assertEqual(
            getattr(response, "status_code", response),
            201,
            getattr(response, "data", response),
        )
        order = Order.objects.get(user=self.buyer)
        self.assertEqual(
            order.coupon_id, coupon.pk, "the coupon applied while waiting was dropped"
        )
        self.assertEqual(order.total_amount, Decimal("139.00"))

    def test_sign_in_merge_deleting_the_cart_before_its_lock_is_not_a_500(self):
        client = APIClient()
        client.force_authenticate(user=self.buyer)
        added = client.post(
            "/api/v1/store/cart/", {"product_id": self.product.id}, format="json"
        )
        self.assertEqual(added.status_code, 201, added.data)
        cart = Cart.objects.get(user=self.buyer)
        real_lock = checkout_module.lock_user

        def merge_then_lock(user):
            # A sign-in merge deletes the session cart while checkout waits.
            Cart.objects.filter(pk=cart.pk).delete()
            return real_lock(user)

        with mock.patch.object(checkout_module, "lock_user", merge_then_lock):
            try:
                response = client.post(
                    "/api/v1/store/orders/checkout/",
                    self._payload(),
                    format="json",
                    HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex,
                )
            except Cart.DoesNotExist:
                self.fail(
                    "a cart deleted while checkout waited raised Cart.DoesNotExist"
                )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data["error"], "Cart is empty")
        self.assertFalse(Order.objects.filter(user=self.buyer).exists())
