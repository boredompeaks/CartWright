"""The stock lock must admit the deferred FK's KEY SHARE at COMMIT.

Django creates every PostgreSQL foreign key DEFERRABLE INITIALLY DEFERRED, so
a child write (cart line, order item, reservation, ledger) validates its
Product and ProductVariant references at COMMIT with FOR KEY SHARE. Checkout
and the capture writer hold those rows through ``orders.inventory``
``lock_product_rows``; a plain FOR UPDATE makes every child writer wait (and
time out at 55P03 under the path's lock_timeout) while a FOR NO KEY UPDATE
still serializes writers against each other and against products' FOR UPDATE
writers. These real-thread PostgreSQL pins hold the stock lock with a barrier
and attempt the deferred check, writer exclusion and the full
verify+webhook+capture+cart+admin interleaving.
"""

import hashlib
import hmac
import json
import threading
import time
import unittest
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import razorpay
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import OperationalError, close_old_connections, connection, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.utils import CursorWrapper
from django.test import TransactionTestCase, override_settings, tag
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from orders import inventory as inventory_module
from orders.models import Order, PaymentEvent
from products.models import Product, ProductVariant, StockMovement, StockReservation

HOT_STOCK = 100
WEBHOOK_SECRET = "TESTINGONLY-WEBHOOK-SECRET-DO-NOT-USE"
WEBHOOK_URL = "/api/v1/webhooks/razorpay/"
GATEWAY_ORDER_ID = "order_HOTKS001"
GATEWAY_PAYMENT_ID = "pay_HOTKS001"


def _sqlstate(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        state = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        if state:
            return state
        exc = exc.__cause__ or exc.__context__
    return None


class _TimeoutCounter:
    """Count PostgreSQL 55P03 lock-timeout refusals across threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self.total = 0

    def record(self, exc):
        if _sqlstate(exc) == "55P03":
            with self._lock:
                self.total += 1

    def patches(self):
        original_execute = CursorWrapper.execute
        original_executemany = CursorWrapper.executemany
        original_commit = BaseDatabaseWrapper.commit

        def execute(wrapper, sql, params=None):
            try:
                return original_execute(wrapper, sql, params)
            except OperationalError as exc:
                self.record(exc)
                raise

        def executemany(wrapper, sql, param_list):
            try:
                return original_executemany(wrapper, sql, param_list)
            except OperationalError as exc:
                self.record(exc)
                raise

        def commit(wrapper):
            try:
                return original_commit(wrapper)
            except OperationalError as exc:
                self.record(exc)
                raise

        return (
            mock.patch.object(CursorWrapper, "execute", execute),
            mock.patch.object(CursorWrapper, "executemany", executemany),
            mock.patch.object(BaseDatabaseWrapper, "commit", commit),
        )


@tag("orders")
@unittest.skipUnless(connection.vendor == "postgresql", "real PG lock proof")
@override_settings(RAZORPAY_WEBHOOK_SECRET=WEBHOOK_SECRET)
class ProductLockKeyShareTests(TransactionTestCase):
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
            sku="HOT-KS-0001",
            price=self.product.price,
            stock=HOT_STOCK,
        )
        self.buyer = User.objects.create_user(
            "ks-buyer", "ks-buyer@example.com", "S3cure-Passphrase!"
        )
        self.rival = User.objects.create_user(
            "ks-rival", "ks-rival@example.com", "S3cure-Passphrase!"
        )
        self.admin = User.objects.create_user(
            "ks-admin", "ks-admin@example.com", "S3cure-Passphrase!"
        )

    def _attempt(self, attempt, lock_timeout_ms=None):
        outcome = {}

        def runner():
            try:
                close_old_connections()
                if lock_timeout_ms is not None:
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "SET lock_timeout = %s", [f"{lock_timeout_ms}ms"]
                        )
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

    def _wait_until_backend_waits(self, backend_pid, timeout=30):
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
        self.fail("the backend never waited on the stock row lock")

    def test_stock_locks_admit_key_share_and_still_serialize_writers(self):
        line = SimpleNamespace(
            product_id=self.product.id,
            variant_id=self.variant.id,
            quantity=1,
        )
        rival_cart = Cart.objects.create(session_id="ks-rival-cart")

        def key_share_product(outcome):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT id FROM products_products "
                        "WHERE id = %s FOR KEY SHARE NOWAIT",
                        [self.product.pk],
                    )
                    outcome["rows"] = cursor.fetchall()

        def key_share_variant(outcome):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT id FROM products_productvariant "
                        "WHERE id = %s FOR KEY SHARE NOWAIT",
                        [self.variant.pk],
                    )
                    outcome["rows"] = cursor.fetchall()

        def deferred_fk_commit(outcome):
            with transaction.atomic():
                CartItem.objects.create(
                    cart=rival_cart,
                    product=self.product,
                    variant=self.variant,
                    quantity=1,
                )
            outcome["committed"] = True

        def second_product_writer(outcome):
            with transaction.atomic():
                Product.objects.select_for_update(no_key=True, nowait=True).get(
                    pk=self.product.pk
                )
                outcome["locked"] = True

        def second_variant_writer(outcome):
            with transaction.atomic():
                ProductVariant.objects.select_for_update(no_key=True, nowait=True).get(
                    pk=self.variant.pk
                )
                outcome["locked"] = True

        def products_product_writer(outcome):
            with transaction.atomic():
                Product.objects.select_for_update(nowait=True).get(pk=self.product.pk)
                outcome["locked"] = True

        def products_variant_writer(outcome):
            with transaction.atomic():
                ProductVariant.objects.select_for_update(nowait=True).get(
                    pk=self.variant.pk
                )
                outcome["locked"] = True

        with transaction.atomic():
            locked_products, variants = inventory_module.lock_product_rows([line])
            self.assertEqual(set(locked_products), {self.product.pk})
            self.assertEqual(set(variants), {self.product.pk})

            product_share = self._attempt(key_share_product)
            variant_share = self._attempt(key_share_variant)
            child = self._attempt(deferred_fk_commit, lock_timeout_ms=300)
            serial_product = self._attempt(second_product_writer)
            serial_variant = self._attempt(second_variant_writer)
            plain_product = self._attempt(products_product_writer)
            plain_variant = self._attempt(products_variant_writer)

        self.assertNotIn("error", product_share, product_share.get("error"))
        self.assertEqual(product_share.get("rows"), [(self.product.pk,)])
        self.assertNotIn("error", variant_share, variant_share.get("error"))
        self.assertEqual(variant_share.get("rows"), [(self.variant.pk,)])
        self.assertNotIn("error", child, child.get("error"))
        self.assertTrue(child.get("committed"))
        self.assertEqual(
            CartItem.objects.filter(
                cart=rival_cart,
                product=self.product,
                variant=self.variant,
                quantity=1,
            ).count(),
            1,
        )

        for outcome, name in (
            (serial_product, "second product NO KEY UPDATE writer"),
            (serial_variant, "second variant NO KEY UPDATE writer"),
            (plain_product, "products FOR UPDATE product writer"),
            (plain_variant, "products FOR UPDATE variant writer"),
        ):
            self.assertNotIn("locked", outcome, f"{name} was admitted")
            self.assertIn("error", outcome, f"{name} was not refused")
            self.assertEqual(_sqlstate(outcome["error"]), "55P03", outcome["error"])

    def _payload(self):
        return {
            "full_name": "Lock Key Share Buyer",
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
            {
                "product_id": self.product.id,
                "variant_id": self.variant.id,
                "quantity": 2,
            },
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
        self.assertEqual(Order.objects.get(pk=order_id).total_amount, Decimal("249.00"))
        with mock.patch.object(razorpay, "Client") as client_cls:
            client_cls.return_value.order.create.return_value = {"id": GATEWAY_ORDER_ID}
            intent = client.post(
                "/api/v1/store/orders/payment/", {"order_id": order_id}, format="json"
            )
        self.assertEqual(intent.status_code, 200, intent.data)
        self.assertEqual(intent.json()["razorpay_order_id"], GATEWAY_ORDER_ID)
        return order_id

    def _capture_payload(self, gateway_order_id):
        return {
            "entity": "event",
            "account_id": "acc_TEST",
            "event": "payment.captured",
            "contains": ["payment"],
            "payload": {
                "payment": {
                    "entity": {
                        "entity": "payment",
                        "id": GATEWAY_PAYMENT_ID,
                        "amount": 24900,
                        "currency": "INR",
                        "order_id": gateway_order_id,
                        "captured": True,
                        "status": "captured",
                    }
                }
            },
        }

    def _sign(self, raw_body):
        return hmac.new(
            WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()

    def test_concurrent_verify_webhook_cart_and_admin_write_on_hot_product(self):
        order_id = self._mint_verifiable_order()
        order = Order.objects.get(pk=order_id)
        results = {}
        results_lock = threading.Lock()

        def record(key, value):
            with results_lock:
                results[key] = value

        capture_locked = threading.Event()
        release_capture = threading.Event()
        webhook_started = threading.Event()
        admin_started = threading.Event()
        cart_done = threading.Event()
        real_lock_product_rows = inventory_module.lock_product_rows

        def pausing_lock_product_rows(lines):
            locked = real_lock_product_rows(lines)
            if threading.current_thread().name == "verify-capture":
                capture_locked.set()
                if not release_capture.wait(timeout=60):
                    raise AssertionError("the capture release barrier timed out")
            return locked

        def verify_worker():
            try:
                close_old_connections()
                client = APIClient()
                client.force_authenticate(user=self.buyer)
                response = client.post(
                    "/api/v1/store/orders/payment/verify/",
                    {
                        "order_id": order_id,
                        "razorpay_order_id": GATEWAY_ORDER_ID,
                        "razorpay_payment_id": GATEWAY_PAYMENT_ID,
                        "razorpay_signature": "sig",
                    },
                    format="json",
                )
                record(
                    "verify",
                    (
                        response.status_code,
                        json.dumps(response.data, default=str),
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - recorded and asserted below
                record("verify", ("error", type(exc).__name__ + ": " + str(exc)))
            finally:
                connection.close()

        def webhook_worker():
            try:
                close_old_connections()
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid = cursor.fetchone()[0]
                record("webhook_pid", pid)
                webhook_started.set()
                raw = json.dumps(self._capture_payload(GATEWAY_ORDER_ID)).encode(
                    "utf-8"
                )
                client = APIClient()
                response = client.post(
                    WEBHOOK_URL,
                    data=raw,
                    content_type="application/json",
                    HTTP_X_RAZORPAY_EVENT_ID="evt_HOTKS001",
                    HTTP_X_RAZORPAY_SIGNATURE=self._sign(raw),
                )
                record(
                    "webhook",
                    (
                        response.status_code,
                        json.dumps(response.data, default=str),
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - recorded and asserted below
                record("webhook", ("error", type(exc).__name__ + ": " + str(exc)))
            finally:
                connection.close()

        def admin_worker():
            try:
                close_old_connections()
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid = cursor.fetchone()[0]
                    cursor.execute("SET lock_timeout = '30000ms'")
                record("admin_pid", pid)
                admin_started.set()
                product = Product.objects.get(pk=self.product.pk)
                product.adjust_stock(
                    self.admin,
                    3,
                    StockMovement.Reason.CORRECTION,
                    note="ks-admin",
                )
                record("admin", "ok")
            except Exception as exc:  # noqa: BLE001 - recorded and asserted below
                record("admin", type(exc).__name__ + ": " + str(exc))
            finally:
                connection.close()

        def cart_worker():
            try:
                close_old_connections()
                client = APIClient()
                client.force_authenticate(user=self.rival)
                response = client.post(
                    "/api/v1/store/cart/",
                    {
                        "product_id": self.product.id,
                        "variant_id": self.variant.id,
                        "quantity": 1,
                    },
                    format="json",
                )
                record(
                    "cart",
                    (
                        response.status_code,
                        json.dumps(response.data, default=str),
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - recorded and asserted below
                record("cart", ("error", type(exc).__name__ + ": " + str(exc)))
            finally:
                cart_done.set()
                connection.close()

        verify_thread = threading.Thread(target=verify_worker, name="verify-capture")
        webhook_thread = threading.Thread(target=webhook_worker, name="webhook")
        admin_thread = threading.Thread(target=admin_worker, name="admin")
        cart_thread = threading.Thread(target=cart_worker, name="cart")

        def verify_fetch(payment_id, timeout=None):
            return {
                "id": GATEWAY_PAYMENT_ID,
                "order_id": GATEWAY_ORDER_ID,
                "amount": 24900,
                "currency": "INR",
                "status": "captured",
            }

        timeouts = _TimeoutCounter()
        execute_patch, executemany_patch, commit_patch = timeouts.patches()
        with (
            mock.patch.object(
                inventory_module,
                "lock_product_rows",
                pausing_lock_product_rows,
            ),
            mock.patch.object(razorpay, "Client") as razorpay_cls,
            execute_patch,
            executemany_patch,
            commit_patch,
        ):
            razorpay_cls.return_value.utility.verify_payment_signature.return_value = (
                None
            )
            razorpay_cls.return_value.payment.fetch.side_effect = verify_fetch
            verify_thread.start()
            try:
                self.assertTrue(
                    capture_locked.wait(timeout=30),
                    "verify never reached the stock lock",
                )
                webhook_thread.start()
                self.assertTrue(webhook_started.wait(timeout=30))
                self._wait_until_backend_waits(results["webhook_pid"])
                admin_thread.start()
                self.assertTrue(admin_started.wait(timeout=30))
                self._wait_until_backend_waits(results["admin_pid"])
                cart_thread.start()
                self.assertTrue(cart_done.wait(timeout=30), "the cart write hung")
            finally:
                release_capture.set()
            for thread in (verify_thread, webhook_thread, admin_thread, cart_thread):
                thread.join(timeout=120)
            self.assertFalse(
                [
                    t.name
                    for t in (verify_thread, webhook_thread, admin_thread, cart_thread)
                    if t.is_alive()
                ],
                "a capture thread hung",
            )

        self.assertEqual(timeouts.total, 0, "a 55P03 lock timeout was raised")
        cart_status, cart_body = results["cart"]
        self.assertEqual(
            cart_status,
            201,
            f"cart write timed out behind the sale lock: {cart_body}",
        )
        self.assertNotIn("55P03", cart_body)
        self.assertEqual(results["verify"][0], 200, results["verify"])
        self.assertEqual(results["webhook"][0], 200, results["webhook"])
        self.assertEqual(results["admin"], "ok")
        for key in ("verify", "webhook", "cart"):
            status, body = results[key]
            self.assertNotIn("55P03", body, f"{key} hit a lock timeout: {body}")

        order.refresh_from_db()
        self.assertEqual(order.status, "confirmed")
        self.assertEqual(order.payment_status, "captured")
        self.assertEqual(order.razorpay_payment_id, GATEWAY_PAYMENT_ID)
        self.assertEqual(Order.objects.filter(user=self.buyer).count(), 1)
        self.assertEqual(Order.objects.count(), 1)

        variant = ProductVariant.objects.get(pk=self.variant.pk)
        self.assertEqual(variant.stock, 101)
        self.assertEqual(
            list(
                StockMovement.objects.filter(order=order).values_list(
                    "reason", "delta", "stock_after", "variant_id"
                )
            ),
            [("sale", -2, 98, self.variant.pk)],
        )
        self.assertEqual(
            list(
                StockMovement.objects.filter(
                    created_by=self.admin, reason="correction"
                ).values_list("delta", "stock_after", "variant_id", "order_id")
            ),
            [(3, 101, self.variant.pk, None)],
        )
        self.assertEqual(
            list(
                StockReservation.objects.filter(order=order).values_list(
                    "status", "quantity", "product_id", "variant_id"
                )
            ),
            [("converted", 2, self.product.pk, self.variant.pk)],
        )
        self.assertEqual(PaymentEvent.objects.count(), 1)
        event = PaymentEvent.objects.get(event_id="evt_HOTKS001")
        self.assertEqual(event.outcome, "refused")
        self.assertEqual(event.order_id, order.pk)
        self.assertEqual(event.gateway_payment_id, GATEWAY_PAYMENT_ID)
        rival_cart = Cart.objects.get(user=self.rival)
        self.assertEqual(
            list(rival_cart.items.values_list("product_id", "variant_id", "quantity")),
            [(self.product.pk, self.variant.pk, 1)],
        )
