"""Sign-in merge mutates only the cart rows whose values change.

Adopting a guest cart into an empty account is one ``cart_cart`` UPDATE with
no throwaway cart row; a merge with no lines and no adoptable coupon writes no
account cart row at all; a line whose capped quantity equals the target's
existing quantity is not an UPDATE either. All existing merge semantics
(quantity sum/cap, coupon precedence, guest deletion, ``cart_id``) stay pinned
against literal final state.
"""

import re
import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.contrib.sessions.backends.db import SessionStore
from django.core.cache import cache, caches
from django.db import IntegrityError, close_old_connections, connection
from django.test import TransactionTestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from cart.services import merge_session_cart_into_user_cart
from common.testing import ApiSettings, ApiTestCase
from products.models import Product


def cart_mutations(ctx):
    """(verb, table) for every DML statement touching the cart tables."""
    out = []
    for query in ctx.captured_queries:
        sql = " ".join(query["sql"].split())
        if "cart_cart" not in sql:
            continue
        verb = sql.split(" ", 1)[0].upper()
        if verb not in ("INSERT", "UPDATE", "DELETE"):
            continue
        table = "cart_cartitem" if '"cart_cartitem"' in sql else "cart_cart"
        out.append((verb, table))
    return out


def cart_ops(ctx):
    return [op for op in cart_mutations(ctx) if op[1] == "cart_cart"]


PASSWORD = "S3cure-Passphrase!"


@tag("cart")
class MergeWriteMinimalityTests(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Rose Aurum", price="10.00", stock=10)
        self.buyer = self.make_user("buyer", password=PASSWORD)
        self.stale = timezone.now() - timedelta(days=5)

    def _guest_cart(self, items=(), client=None):
        client = client or self.client
        cart_id = None
        for product, quantity in items:
            res = client.post(
                "/api/v1/store/cart/",
                {"product_id": product.id, "quantity": quantity},
                format="json",
            )
            self.assertEqual(res.status_code, 201, res.data)
            cart_id = res.data["id"]
        return cart_id

    def _empty_guest_cart(self, client=None):
        """A guest cart row with a session but no lines (add, then drop the line)."""
        cart_id = self._guest_cart([(self.product, 1)], client=client)
        CartItem.objects.filter(cart_id=cart_id).delete()
        return cart_id

    def _stale_cart(self, cart_id):
        Cart.objects.filter(pk=cart_id).update(updated_at=self.stale)

    def _login(self):
        res = self.client.post(
            "/api/v1/account/storefront/login/",
            {"username": "buyer", "password": PASSWORD},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        return res

    def test_adopt_is_one_cart_update_and_no_throwaway_cart(self):
        coupon = self.make_coupon(code="GUEST5", discount_value="5")
        source_id = self._guest_cart([(self.product, 2)])
        Cart.objects.filter(pk=source_id).update(coupon=coupon)

        with CaptureQueriesContext(connection) as ctx:
            res = self._login()

        self.assertEqual(cart_mutations(ctx), [("UPDATE", "cart_cart")])
        cart = Cart.objects.get(pk=source_id)
        self.assertEqual(cart.user, self.buyer)
        self.assertIsNone(cart.session_id)
        self.assertEqual(cart.coupon, coupon)
        self.assertEqual(res.data["cart_id"], source_id)
        self.assertEqual(cart.items.get().quantity, 2)
        self.assertEqual(Cart.objects.filter(user=self.buyer).count(), 1)
        self.assertFalse(Cart.objects.filter(user__isnull=True).exists())

    def test_merge_with_empty_guest_and_empty_account_writes_no_account_row(self):
        target = Cart.objects.create(user=self.buyer)
        self._stale_cart(target.pk)
        guest_id = self._empty_guest_cart()

        with CaptureQueriesContext(connection) as ctx:
            res = self._login()

        self.assertEqual(cart_ops(ctx), [("DELETE", "cart_cart")])
        self.assertEqual(res.data["cart_id"], target.pk)
        self.assertFalse(Cart.objects.filter(pk=guest_id).exists())
        cart = Cart.objects.get(pk=target.pk)
        self.assertEqual(cart.updated_at, self.stale)
        self.assertIsNone(cart.coupon_id)

    def test_merge_with_empty_guest_keeps_existing_account_line_untouched(self):
        target = Cart.objects.create(user=self.buyer)
        item = CartItem.objects.create(cart=target, product=self.product, quantity=4)
        self._stale_cart(target.pk)
        guest_id = self._empty_guest_cart()

        with CaptureQueriesContext(connection) as ctx:
            res = self._login()

        self.assertEqual(cart_ops(ctx), [("DELETE", "cart_cart")])
        self.assertEqual(res.data["cart_id"], target.pk)
        self.assertFalse(Cart.objects.filter(pk=guest_id).exists())
        self.assertEqual(CartItem.objects.get(pk=item.pk).quantity, 4)
        self.assertEqual(Cart.objects.get(pk=target.pk).updated_at, self.stale)

    def test_merge_with_lines_sums_adds_and_refreshes_updated_at(self):
        other = self.make_product(name="Oud Royale", price="10.00", stock=10)
        target = Cart.objects.create(user=self.buyer)
        CartItem.objects.create(cart=target, product=self.product, quantity=1)
        self._stale_cart(target.pk)
        guest_id = self._guest_cart([(self.product, 2), (other, 1)])

        with CaptureQueriesContext(connection) as ctx:
            res = self._login()

        self.assertEqual(
            cart_ops(ctx), [("UPDATE", "cart_cart"), ("DELETE", "cart_cart")]
        )
        self.assertEqual(res.data["cart_id"], target.pk)
        self.assertFalse(Cart.objects.filter(pk=guest_id).exists())
        cart = Cart.objects.get(pk=target.pk)
        self.assertEqual(cart.items.get(product=self.product).quantity, 3)
        self.assertEqual(cart.items.get(product=other).quantity, 1)
        self.assertIsNone(cart.coupon_id)
        self.assertGreater(cart.updated_at, self.stale)

    def test_unchanged_cap_does_not_update_line_or_account_cart(self):
        """Stock-capped merge back to the existing quantity changes nothing."""
        self.product.variants.update(stock=3)
        target = Cart.objects.create(user=self.buyer)
        item = CartItem.objects.create(cart=target, product=self.product, quantity=3)
        self._stale_cart(target.pk)
        guest_id = self._guest_cart([(self.product, 2)])

        with CaptureQueriesContext(connection) as ctx:
            res = self._login()

        self.assertEqual(cart_ops(ctx), [("DELETE", "cart_cart")])
        self.assertNotIn(("UPDATE", "cart_cartitem"), cart_mutations(ctx))
        self.assertEqual(CartItem.objects.get(pk=item.pk).quantity, 3)
        self.assertEqual(Cart.objects.get(pk=target.pk).updated_at, self.stale)
        self.assertFalse(Cart.objects.filter(pk=guest_id).exists())
        self.assertEqual(res.data["cart_id"], target.pk)

    def test_unchanged_first_line_does_not_stop_the_next_line_merging(self):
        self.product.variants.update(stock=3)
        other = self.make_product(name="Oud Royale", price="10.00", stock=10)
        target = Cart.objects.create(user=self.buyer)
        CartItem.objects.create(cart=target, product=self.product, quantity=3)
        self._stale_cart(target.pk)
        self._guest_cart([(self.product, 2), (other, 1)])

        res = self._login()

        cart = Cart.objects.get(pk=target.pk)
        self.assertEqual(res.data["cart_id"], cart.pk)
        self.assertEqual(cart.items.get(product=self.product).quantity, 3)
        self.assertEqual(cart.items.get(product=other).quantity, 1)
        self.assertGreater(cart.updated_at, self.stale)

    def test_dropped_sold_out_line_does_not_stop_the_next_line_merging(self):
        sold_out = self.make_product(name="Sold Out", price="10.00", stock=0)
        other = self.make_product(name="Oud Royale", price="10.00", stock=10)
        target = Cart.objects.create(user=self.buyer)
        self._stale_cart(target.pk)
        guest_id = self._guest_cart([(self.product, 1)])
        CartItem.objects.filter(cart_id=guest_id).update(product=sold_out)
        res = self.client.post(
            "/api/v1/store/cart/",
            {"product_id": other.id, "quantity": 1},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)

        res = self._login()

        cart = Cart.objects.get(pk=target.pk)
        self.assertEqual(res.data["cart_id"], cart.pk)
        self.assertEqual([item.product_id for item in cart.items.all()], [other.id])
        self.assertEqual(cart.items.get().quantity, 1)
        self.assertGreater(cart.updated_at, self.stale)

    def test_dropping_an_existing_line_refreshes_the_cart(self):
        sold_out = self.make_product(name="Sold Out", price="10.00", stock=0)
        target = Cart.objects.create(user=self.buyer)
        CartItem.objects.create(cart=target, product=sold_out, quantity=2)
        self._stale_cart(target.pk)
        guest_id = self._guest_cart([(self.product, 1)])
        CartItem.objects.filter(cart_id=guest_id).update(product=sold_out)

        res = self._login()

        cart = Cart.objects.get(pk=target.pk)
        self.assertEqual(res.data["cart_id"], cart.pk)
        self.assertEqual(cart.items.count(), 0)
        self.assertGreater(cart.updated_at, self.stale)

    def test_guest_coupon_adopted_once_and_account_cart_coupon_wins(self):
        guest_coupon = self.make_coupon(code="GUEST5", discount_value="5")
        account_coupon = self.make_coupon(code="ACCOUNT5", discount_value="5")

        target = Cart.objects.create(user=self.buyer)
        self._stale_cart(target.pk)
        guest_id = self._guest_cart([(self.product, 1)])
        Cart.objects.filter(pk=guest_id).update(coupon=guest_coupon)

        with CaptureQueriesContext(connection) as ctx:
            res = self._login()

        self.assertEqual(
            cart_ops(ctx), [("UPDATE", "cart_cart"), ("DELETE", "cart_cart")]
        )
        cart = Cart.objects.get(pk=target.pk)
        self.assertEqual(res.data["cart_id"], cart.pk)
        self.assertEqual(cart.coupon, guest_coupon)
        self.assertEqual(cart.items.get().quantity, 1)
        self.assertGreater(cart.updated_at, self.stale)

        # Second sign-in: the account coupon is never overwritten, and the
        # empty guest cart's coupon is not written to the account row.
        self.client.credentials()
        other_guest = self._empty_guest_cart()
        Cart.objects.filter(pk=other_guest).update(coupon=account_coupon)
        with CaptureQueriesContext(connection) as ctx:
            res = self._login()

        self.assertEqual(cart_ops(ctx), [("DELETE", "cart_cart")])
        cart = Cart.objects.get(pk=target.pk)
        self.assertEqual(res.data["cart_id"], cart.pk)
        self.assertEqual(cart.coupon, guest_coupon)
        self.assertEqual(cart.items.get().quantity, 1)

    def test_legacy_line_adopts_guest_variant_without_rewriting_equal_quantity(self):
        variant = self.product.variants.get()
        variant.stock = 2
        variant.save(update_fields=["stock"])
        target = Cart.objects.create(user=self.buyer)
        item = CartItem.objects.create(cart=target, product=self.product, quantity=2)
        self._stale_cart(target.pk)
        source = Cart.objects.create(session_id="legacy-guest")
        CartItem.objects.create(
            cart=source, product=self.product, variant=variant, quantity=2
        )

        request = SimpleNamespace(session=SimpleNamespace(session_key="legacy-guest"))
        cart = merge_session_cart_into_user_cart(request, self.buyer)

        self.assertEqual(cart.pk, target.pk)
        merged = CartItem.objects.get(pk=item.pk)
        self.assertEqual(merged.variant_id, variant.id)
        self.assertEqual(merged.quantity, 2)
        self.assertFalse(Cart.objects.filter(pk=source.pk).exists())
        self.assertGreater(Cart.objects.get(pk=target.pk).updated_at, self.stale)

    def test_adopt_conflict_fallback_ignores_other_errors_and_missing_winner(self):
        source = Cart.objects.create(session_id="adopt-guest")
        request = SimpleNamespace(session=SimpleNamespace(session_key="adopt-guest"))
        real_save = Cart.save
        calls = []

        def save_fails_unrelated_once(cart, *args, **kwargs):
            calls.append(cart.pk)
            if len(calls) == 1:
                raise IntegrityError("NOT NULL constraint failed: cart_cart.user_id")
            return real_save(cart, *args, **kwargs)

        with mock.patch.object(Cart, "save", new=save_fails_unrelated_once):
            with self.assertRaisesMessage(IntegrityError, "NOT NULL"):
                merge_session_cart_into_user_cart(request, self.buyer)
        self.assertEqual(len(calls), 1)
        self.assertTrue(Cart.objects.filter(pk=source.pk, user__isnull=True).exists())

        saves = []

        def save_conflicts_once(cart, *args, **kwargs):
            saves.append(cart.pk)
            if len(saves) == 1:
                raise IntegrityError("UNIQUE constraint failed: cart_cart.user_id")
            return real_save(cart, *args, **kwargs)

        with mock.patch.object(Cart, "save", new=save_conflicts_once):
            cart = merge_session_cart_into_user_cart(request, self.buyer)

        self.assertEqual(len(saves), 2)
        self.assertEqual(cart.pk, source.pk)
        adopted = Cart.objects.get(pk=source.pk)
        self.assertEqual(adopted.user, self.buyer)
        self.assertIsNone(adopted.session_id)
        self.assertEqual(Cart.objects.filter(user=self.buyer).count(), 1)


@ApiSettings
@tag("cart")
@override_settings(ADMISSION_ENABLED=False)
class ConcurrentSignInMergeWriteTests(TransactionTestCase):
    """Two browsers sign one account in at once: one cart, all lines."""

    def setUp(self):
        cache.clear()
        caches["alerts"].clear()
        self.product_a = Product.objects.create(
            name="Race A",
            description="d",
            price="10.00",
            size=50,
            stock=10,
            category="Floral",
        )
        self.product_b = Product.objects.create(
            name="Race B",
            description="d",
            price="10.00",
            size=50,
            stock=10,
            category="Floral",
        )
        self.product_c = Product.objects.create(
            name="Race C",
            description="d",
            price="10.00",
            size=50,
            stock=10,
            category="Floral",
        )
        for product in (self.product_a, self.product_b, self.product_c):
            product.variants.create(name="Default", price="10.00", stock=10)
        self.buyer = User.objects.create_user(
            username="racebuyer",
            email="racebuyer@example.com",
            password=PASSWORD,
        )

    def _session_key(self):
        session = SessionStore()
        session.create()
        return session.session_key

    def _guest_cart(self, session_key, items):
        cart = Cart.objects.create(session_id=session_key)
        for product, quantity in items:
            CartItem.objects.create(cart=cart, product=product, quantity=quantity)
        return cart

    def _request(self, session_key):
        return SimpleNamespace(session=SimpleNamespace(session_key=session_key))

    def _browser(self, items):
        client = APIClient()
        cart_id = None
        for product, quantity in items:
            res = client.post(
                "/api/v1/store/cart/",
                {"product_id": product.id, "quantity": quantity},
                format="json",
            )
            self.assertEqual(res.status_code, 201, res.data)
            cart_id = res.data["id"]
        return client, cart_id

    def test_concurrent_storefront_logins_converge_on_one_cart_with_all_lines(self):
        if connection.vendor != "postgresql":
            self.skipTest("real row locks are required; sqlite serialises writers")

        client_a, cart_a = self._browser([(self.product_a, 1), (self.product_b, 1)])
        client_b, cart_b = self._browser([(self.product_b, 2), (self.product_c, 1)])
        barrier = threading.Barrier(2)
        results = {}
        lock = threading.Lock()

        def worker(label, client):
            close_old_connections()
            try:
                with CaptureQueriesContext(connection) as ctx:
                    barrier.wait(timeout=10)
                    response = client.post(
                        "/api/v1/account/storefront/login/",
                        {"username": "racebuyer", "password": PASSWORD},
                        format="json",
                    )
                entry = {
                    "status": response.status_code,
                    "mutations": cart_mutations(ctx),
                    "deletes": [
                        query["sql"]
                        for query in ctx.captured_queries
                        if query["sql"].lstrip().upper().startswith("DELETE")
                        and '"cart_cart"' in query["sql"]
                    ],
                }
                if response.status_code == 200:
                    entry["cart_id"] = response.data.get("cart_id")
            except Exception as exc:  # noqa: BLE001 - surfaced in the assertions below
                entry = {"error": repr(exc)}
            finally:
                connection.close()
            with lock:
                results[label] = entry

        threads = [
            threading.Thread(target=worker, args=("a", client_a)),
            threading.Thread(target=worker, args=("b", client_b)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(
            [thread for thread in threads if thread.is_alive()],
            "a concurrent sign-in thread hung",
        )

        self.assertEqual(set(results), {"a", "b"})
        for entry in results.values():
            self.assertNotIn("error", entry, results)
            self.assertEqual(entry["status"], 200, results)
            self.assertIsNotNone(entry["cart_id"], results)

        account_cart = Cart.objects.get(user=self.buyer)
        self.assertEqual(Cart.objects.filter(user=self.buyer).count(), 1)
        self.assertFalse(Cart.objects.filter(user__isnull=True).exists())
        self.assertFalse(Cart.objects.filter(session_id__isnull=False).exists())
        self.assertEqual(
            {entry["cart_id"] for entry in results.values()},
            {account_cart.pk},
            results,
        )
        quantities = {
            item.product_id: item.quantity for item in account_cart.items.all()
        }
        self.assertEqual(
            quantities,
            {self.product_a.id: 1, self.product_b.id: 3, self.product_c.id: 1},
        )

        all_ops = [op for entry in results.values() for op in entry["mutations"]]
        self.assertNotIn(("INSERT", "cart_cart"), all_ops, results)
        deleted_ids = []
        for sql in [q for entry in results.values() for q in entry["deletes"]]:
            match = re.search(r'"cart_cart"\."id" IN \((\d+)\)', sql)
            self.assertIsNotNone(match, sql)
            deleted_ids.append(int(match.group(1)))
        self.assertEqual(deleted_ids, [cart_a if cart_a != account_cart.pk else cart_b])

    def test_concurrent_sign_ins_converge_on_one_cart_with_all_lines(self):
        if connection.vendor != "postgresql":
            self.skipTest("real row locks are required; sqlite serialises writers")

        key_a = self._session_key()
        key_b = self._session_key()
        cart_a = self._guest_cart(key_a, [(self.product_a, 1), (self.product_b, 1)])
        cart_b = self._guest_cart(key_b, [(self.product_b, 2), (self.product_c, 1)])
        barrier = threading.Barrier(2)
        results = {}
        lock = threading.Lock()

        def worker(label, session_key):
            close_old_connections()
            try:
                with CaptureQueriesContext(connection) as ctx:
                    barrier.wait(timeout=10)
                    cart = merge_session_cart_into_user_cart(
                        self._request(session_key), self.buyer
                    )
                entry = {
                    "cart_id": cart.pk,
                    "mutations": cart_mutations(ctx),
                    "deletes": [
                        query["sql"]
                        for query in ctx.captured_queries
                        if query["sql"].lstrip().upper().startswith("DELETE")
                        and '"cart_cart"' in query["sql"]
                    ],
                }
            except Exception as exc:  # noqa: BLE001 - surfaced in the assertions below
                entry = {"error": repr(exc)}
            finally:
                connection.close()
            with lock:
                results[label] = entry

        threads = [
            threading.Thread(target=worker, args=("a", key_a)),
            threading.Thread(target=worker, args=("b", key_b)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(
            [thread for thread in threads if thread.is_alive()],
            "a concurrent sign-in thread hung",
        )

        self.assertEqual(set(results), {"a", "b"})
        for entry in results.values():
            self.assertNotIn("error", entry, results)
            self.assertIsNotNone(entry["cart_id"], results)

        account_cart = Cart.objects.get(user=self.buyer)
        self.assertEqual(Cart.objects.filter(user=self.buyer).count(), 1)
        self.assertFalse(Cart.objects.filter(user__isnull=True).exists())
        self.assertFalse(Cart.objects.filter(session_id__in=[key_a, key_b]).exists())
        self.assertEqual(
            {entry["cart_id"] for entry in results.values()},
            {account_cart.pk},
            results,
        )
        quantities = {
            item.product_id: item.quantity for item in account_cart.items.all()
        }
        self.assertEqual(
            quantities,
            {self.product_a.id: 1, self.product_b.id: 3, self.product_c.id: 1},
        )

        all_ops = [op for entry in results.values() for op in entry["mutations"]]
        self.assertNotIn(("INSERT", "cart_cart"), all_ops, results)
        deleted_ids = []
        for sql in [q for entry in results.values() for q in entry["deletes"]]:
            match = re.search(r'"cart_cart"\."id" IN \((\d+)\)', sql)
            self.assertIsNotNone(match, sql)
            deleted_ids.append(int(match.group(1)))
        self.assertEqual(
            deleted_ids, [cart_a.pk if cart_a.pk != account_cart.pk else cart_b.pk]
        )
