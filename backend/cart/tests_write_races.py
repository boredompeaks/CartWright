"""Cart writers against each other and the sign-in merge, on real PostgreSQL."""

import re
import threading
import unittest
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection, transaction
from django.db.backends.signals import connection_created
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from cart.services import merge_session_cart_into_user_cart
from orders.inventory import commit_order_sale
from orders.models import Coupon, Order, OrderItem
from products.models import Product
from shipping.fake import FakeShippingAdapter
from shipping.lifecycle import sync_shipment_tracking
from shipping.models import Shipment
from shipping.provider import CarrierScan

CART_URL = "/api/v1/store/cart/"
COUPON_URL = "/api/v1/store/cart/coupon/"


@contextmanager
def paused(model, method, after=False):
    """Hold the thread named "first" at ``model.method`` until released."""
    real = getattr(model, method)
    reached, release = threading.Event(), threading.Event()

    def gated(instance, *args, **kwargs):
        if threading.current_thread().name != "first" or reached.is_set():
            return real(instance, *args, **kwargs)
        result = real(instance, *args, **kwargs) if after else None
        reached.set()
        assert release.wait(timeout=20), "never released"
        return result if after else real(instance, *args, **kwargs)

    with patch.object(model, method, gated):
        yield reached, release


@contextmanager
def paused_at_sql(pattern, after=False, name="first"):
    """Hold thread ``name`` at its first statement matching ``pattern``."""
    reached, release = threading.Event(), threading.Event()

    def gate(execute, sql, params, many, context):
        if reached.is_set() or not re.search(pattern, sql, re.S):
            return execute(sql, params, many, context)
        result = execute(sql, params, many, context) if after else None
        reached.set()
        assert release.wait(timeout=20), "never released"
        return result if after else execute(sql, params, many, context)

    def install(sender, connection, **kwargs):
        if threading.current_thread().name == name:
            connection.execute_wrappers.append(gate)

    # Each thread opens its own connection, so this wraps only that thread's.
    connection_created.connect(install)
    try:
        yield reached, release
    finally:
        connection_created.disconnect(install)


def _spawn(name, call, outcome, started=None):
    def run():
        try:
            if started is not None:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    started.append(cursor.fetchone()[0])
            outcome[name] = call()
        except Exception as exc:  # noqa: BLE001 - surfaced by assertions
            outcome[name] = repr(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run, name=name)
    thread.start()
    return thread


def _settle(thread, pids):
    """Return once ``thread`` has finished or PostgreSQL shows it lock-blocked."""
    for _ in range(2000):
        thread.join(timeout=0.01)
        if not thread.is_alive():
            return
        if pids:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM pg_stat_activity "
                    "WHERE pid = %s AND wait_event_type = 'Lock'",
                    [pids[0]],
                )
                if cursor.fetchone():
                    return
    raise AssertionError("second writer neither finished nor blocked")


# pytest (mutmut) leaves admission control on, which sheds the second writer.
@tag("cart")
@override_settings(ADMISSION_ENABLED=False)
@unittest.skipUnless(connection.vendor == "postgresql", "real row locks")
class CartWriteRaceTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="racer", password="x")
        self.product = Product.objects.create(
            name="Race Rose",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=100,
            category="Floral",
        )
        self.variant = self.product.variants.create(
            name="A", sku="RACE-A", price=Decimal("10.00"), stock=100
        )

    def _account_cart(self, *lines):
        cart = Cart.objects.create(user=self.user)
        for variant, quantity in lines:
            CartItem.objects.create(
                cart=cart, product=self.product, variant=variant, quantity=quantity
            )
        return cart

    def _guest_cart(self, *lines):
        """A guest browser and its cart holding ``lines``."""
        client = APIClient()
        response = client.post(
            CART_URL, {"product_id": self.product.id, "quantity": 1}, format="json"
        )
        assert response.status_code == 201, response.data
        cart = Cart.objects.get(id=response.data["id"])
        cart.items.all().delete()
        for variant, quantity in lines:
            CartItem.objects.create(
                cart=cart, product=self.product, variant=variant, quantity=quantity
            )
        return client, cart

    def _merge(self, session_key):
        request = SimpleNamespace(session=SimpleNamespace(session_key=session_key))
        return lambda: merge_session_cart_into_user_cart(request, self.user).id

    def _account(self, method, url, body=None):
        client = APIClient()
        client.force_authenticate(user=self.user)
        return self._request(client, method, url, body)

    def _request(self, client, method, url, body=None):
        def call():
            response = getattr(client, method)(url, body, format="json")
            return response.status_code, response.data.get("error")

        return call

    def _add_body(self, quantity, variant=None):
        body = {"product_id": self.product.id, "quantity": quantity}
        if variant is not None:
            body["variant_id"] = variant.id
        return body

    def _interleave(self, gate, first, second):
        """Park ``first`` at ``gate``, run ``second`` as far as it can, release."""
        reached, release = gate
        outcome, pids = {}, []
        leader = _spawn("first", first, outcome)
        self.assertTrue(reached.wait(timeout=20), outcome)
        follower = _spawn("second", second, outcome, pids)
        _settle(follower, pids)
        release.set()
        leader.join(timeout=30)
        follower.join(timeout=30)
        self.assertFalse(leader.is_alive() or follower.is_alive(), outcome)
        return outcome["first"], outcome["second"]

    def _lines(self, cart):
        return [
            (line.variant_id, line.quantity)
            for line in CartItem.objects.filter(cart=cart)
        ]

    def _merge_first(self, account_lines, guest_lines, method, url_for, body):
        """The merge parks before its first line write; an account request runs."""
        account = self._account_cart(*account_lines)
        _, guest = self._guest_cart(*guest_lines)
        url = url_for(account)
        with paused(CartItem, "save") as gate:
            merged, response = self._interleave(
                gate,
                self._merge(guest.session_id),
                self._account(method, url, body),
            )
        self.assertEqual(merged, account.id)
        return account, response

    def test_add_to_an_existing_line_during_the_merge_keeps_both_quantities(self):
        account, response = self._merge_first(
            [(None, 1)],
            [(None, 2)],
            "post",
            lambda cart: CART_URL,
            self._add_body(5),
        )

        self.assertEqual(response, (201, None))
        self.assertEqual(self._lines(account), [(None, 8)])

    def test_adoption_during_the_merge_keeps_both_quantities(self):
        account, response = self._merge_first(
            [(None, 1)],
            [(self.variant, 2)],
            "post",
            lambda cart: CART_URL,
            self._add_body(5, self.variant),
        )

        self.assertEqual(response, (201, None))
        self.assertEqual(self._lines(account), [(self.variant.id, 8)])

    def test_add_of_a_line_the_merge_is_creating_keeps_both_quantities(self):
        account, response = self._merge_first(
            [], [(None, 2)], "post", lambda cart: CART_URL, self._add_body(5)
        )

        self.assertEqual(response, (201, None))
        self.assertEqual(self._lines(account), [(None, 7)])

    def test_unnamed_add_folds_into_the_variant_line_the_merge_creates(self):
        account, response = self._merge_first(
            [],
            [(self.variant, 2)],
            "post",
            lambda cart: CART_URL,
            self._add_body(5),
        )

        self.assertEqual(response, (201, None))
        self.assertEqual(self._lines(account), [(self.variant.id, 7)])

    def test_named_add_adopts_the_legacy_line_the_merge_creates(self):
        account, response = self._merge_first(
            [],
            [(None, 2)],
            "post",
            lambda cart: CART_URL,
            self._add_body(5, self.variant),
        )

        self.assertEqual(response, (201, None))
        self.assertEqual(self._lines(account), [(self.variant.id, 7)])

    def test_add_over_stock_after_the_merge_creates_the_line_is_refused(self):
        self.variant.stock = 6
        self.variant.save(update_fields=["stock"])

        account, response = self._merge_first(
            [],
            [(self.variant, 2)],
            "post",
            lambda cart: CART_URL,
            self._add_body(5, self.variant),
        )

        self.assertEqual(response, (400, "Not enough stock"))
        self.assertEqual(self._lines(account), [(self.variant.id, 2)])

    def test_unnamed_add_is_refused_once_the_merge_creates_two_variant_lines(self):
        other = self.product.variants.create(
            name="B", sku="RACE-B", price=Decimal("20.00"), stock=100
        )

        account, response = self._merge_first(
            [],
            [(self.variant, 2), (other, 3)],
            "post",
            lambda cart: CART_URL,
            self._add_body(5),
        )

        self.assertEqual(response, (400, "variant_id is required"))
        self.assertEqual(self._lines(account), [(self.variant.id, 2), (other.id, 3)])

    def test_quantity_update_during_the_merge_applies_after_it(self):
        account, response = self._merge_first(
            [(None, 1)],
            [(None, 2)],
            "patch",
            lambda cart: f"{CART_URL}{cart.items.get().id}/",
            {"quantity": 4},
        )

        self.assertEqual(response, (200, None))
        self.assertEqual(self._lines(account), [(None, 4)])

    def test_line_removal_during_the_merge_applies_after_it(self):
        account, response = self._merge_first(
            [(None, 1)],
            [(None, 2)],
            "delete",
            lambda cart: f"{CART_URL}{cart.items.get().id}/",
            None,
        )

        self.assertEqual(response, (200, None))
        self.assertEqual(self._lines(account), [])

    def test_merge_during_an_uncommitted_add_waits_instead_of_deadlocking(self):
        account = self._account_cart()
        _, guest = self._guest_cart((None, 2))

        with paused(CartItem, "save", after=True) as gate:
            response, merged = self._interleave(
                gate,
                self._account("post", CART_URL, self._add_body(5)),
                self._merge(guest.session_id),
            )

        self.assertEqual(response, (201, None))
        self.assertEqual(merged, account.id)
        self.assertEqual(self._lines(account), [(None, 7)])

    def _guest_write_during_merge(self, account_exists, method, suffix, body):
        """A guest write that waits out the merge of its own cart."""
        client, guest = self._guest_cart((None, 2))
        if account_exists:
            self._account_cart()
            gate_at = (Cart, "delete")
        else:
            gate_at = (Cart, "save")
        url = suffix(guest)
        with paused(*gate_at) as gate:
            merged, response = self._interleave(
                gate,
                self._merge(guest.session_id),
                self._request(client, method, url, body),
            )
        account = Cart.objects.get(user=self.user)
        self.assertEqual(merged, account.id)
        self.assertEqual(response, (404, "Cart not found"))
        self.assertEqual(self._lines(account), [(None, 2)])
        self.assertIsNone(account.coupon_id)
        self.assertEqual(Cart.objects.count(), 1)

    def test_guest_writes_on_a_merged_away_cart_are_404(self):
        Coupon.objects.create(
            code="RACE10",
            discount_type="percentage",
            discount_value=Decimal("10"),
            valid_from=timezone.now() - timedelta(days=1),
            valid_until=timezone.now() + timedelta(days=1),
        )

        def line(cart):
            return f"{CART_URL}{cart.items.get().id}/"

        cases = {
            "add": ("post", lambda cart: CART_URL, self._add_body(5)),
            "update": ("patch", line, {"quantity": 9}),
            "remove": ("delete", line, None),
            "apply coupon": ("post", lambda cart: COUPON_URL, {"code": "RACE10"}),
            "clear coupon": ("delete", lambda cart: COUPON_URL, None),
        }
        for account_exists in (True, False):
            for name, (method, url, body) in cases.items():
                with self.subTest(name, account_exists=account_exists):
                    Cart.objects.all().delete()
                    cache.clear()
                    self._guest_write_during_merge(account_exists, method, url, body)

    def test_unnamed_add_survives_another_committing_between_its_lookups(self):
        cart = self._account_cart()
        first = self._account("post", CART_URL, self._add_body(1))
        second = self._account("post", CART_URL, self._add_body(1))
        outcome, reads = {}, []

        def other_add_commits(execute, sql, params, many, context):
            if "cart_cartitem" in sql and sql.startswith("SELECT"):
                reads.append(sql)
            locks_cart = 'FROM "cart_cart" ' in sql and "FOR UPDATE" in sql
            if "first" not in outcome and (locks_cart or len(reads) == 3):
                outcome["first"] = None
                _spawn("first", first, outcome).join(timeout=20)
            return execute(sql, params, many, context)

        def wrapped():
            with connection.execute_wrapper(other_add_commits):
                return second()

        _spawn("second", wrapped, outcome).join(timeout=30)

        self.assertEqual(outcome, {"first": (201, None), "second": (201, None)})
        self.assertEqual(self._lines(cart), [(None, 2)])

    def test_quantity_only_update_keeps_the_variant_the_merge_adopts(self):
        account, response = self._merge_first(
            [(None, 1)],
            [(self.variant, 2)],
            "patch",
            lambda cart: f"{CART_URL}{cart.items.get().id}/",
            {"quantity": 4},
        )

        self.assertEqual(response, (200, None))
        self.assertEqual(self._lines(account), [(self.variant.id, 4)])

    def _removal_first(self, method, url_for, body):
        """A removal parks holding the cart lock; another account write runs."""
        cart = self._account_cart((None, 1))
        line_url = f"{CART_URL}{cart.items.get().id}/"
        with paused(CartItem, "delete") as gate:
            removed, response = self._interleave(
                gate,
                self._account("delete", line_url),
                self._account(method, url_for(line_url), body),
            )
        self.assertEqual(removed, (200, None))
        return cart, response

    def test_update_of_a_removed_line_does_not_bring_it_back(self):
        cart, response = self._removal_first(
            "patch", lambda line_url: line_url, {"quantity": 4}
        )

        self.assertEqual(response, (404, "Cart item not found"))
        self.assertEqual(self._lines(cart), [])

    def test_add_over_a_removed_line_starts_from_the_added_quantity(self):
        cart, response = self._removal_first(
            "post", lambda line_url: CART_URL, self._add_body(5)
        )

        self.assertEqual(response, (201, None))
        self.assertEqual(self._lines(cart), [(None, 5)])

    def _sold_order(self, cart, payment_method="prepaid"):
        """An order for two units, linked to ``cart`` and awaiting its cleanup."""
        cod = payment_method == "cod"
        order = Order.objects.create(
            user=self.user,
            order_number="ORD-2026-RACE01",
            full_name="Racer",
            phone="9876500011",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            status="shipped" if cod else "pending",
            payment_status="cod_pending" if cod else "pending",
            payment_method=payment_method,
            total_amount=Decimal("20.00"),
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            price=self.product.price,
            quantity=2,
            subtotal=Decimal("20.00"),
        )
        Cart.objects.filter(pk=cart.pk).update(order=order)
        return order

    def _capture(self, order):
        def call():
            with transaction.atomic():
                commit_order_sale(order)
            return "swept"

        return call

    def _cod_delivery(self, order):
        shipment = Shipment.objects.create(
            order=order,
            tracking_number="RACE-COD-1",
            carrier="Fake",
            status=Shipment.Status.IN_TRANSIT,
            cod_amount=order.total_amount,
        )
        adapter = FakeShippingAdapter(scans=[CarrierScan(status="delivered")])

        def call():
            sync_shipment_tracking(shipment, adapter)
            return "swept"

        return call

    def _sold_cart(self, payment_method):
        """A fresh two-unit cart and the path that will delete its line."""
        Order.objects.all().delete()
        Cart.objects.all().delete()
        cache.clear()
        cart = self._account_cart((None, 2))
        sweep = self._cod_delivery if payment_method == "cod" else self._capture
        return cart, sweep(self._sold_order(cart, payment_method))

    def test_update_after_a_sale_cleanup_is_404_not_500(self):
        for method in ("prepaid", "cod"):
            with self.subTest(method):
                cart, sweep = self._sold_cart(method)
                url = f"{CART_URL}{cart.items.get().id}/"
                with paused_at_sql('DELETE FROM "cart_cartitem"', after=True) as gate:
                    swept, response = self._interleave(
                        gate, sweep, self._account("patch", url, {"quantity": 5})
                    )

                self.assertEqual(swept, "swept")
                self.assertEqual(response, (404, "Cart item not found"))
                self.assertEqual(self._lines(cart), [])

    def test_sale_cleanup_waits_for_an_update_holding_the_line(self):
        for method in ("prepaid", "cod"):
            with self.subTest(method):
                cart, sweep = self._sold_cart(method)
                url = f"{CART_URL}{cart.items.get().id}/"
                with paused_at_sql('UPDATE "cart_cartitem"') as gate:
                    response, swept = self._interleave(
                        gate, self._account("patch", url, {"quantity": 5}), sweep
                    )

                self.assertEqual(response, (200, None))
                self.assertEqual(swept, "swept")
                self.assertEqual(self._lines(cart), [(None, 3)])

    def test_add_folding_into_a_line_under_cleanup_still_adds_its_units(self):
        cart = self._account_cart()
        sweep = self._capture(self._sold_order(cart))
        add = self._account("post", CART_URL, self._add_body(3))
        outcome, pids = {}, []

        # Park the add between its empty lookup and its cart lock.
        with paused_at_sql('FROM "cart_cart" .*FOR UPDATE', name="add") as lookup_gate:
            adder = _spawn("add", add, outcome, pids)
            self.assertTrue(lookup_gate[0].wait(timeout=20), outcome)
            # The order has no cart record, so only a line that old is taken.
            CartItem.objects.create(
                cart=cart,
                product=self.product,
                quantity=2,
                created_at=Order.objects.get().created_at,
            )
            with paused_at_sql('DELETE FROM "cart_cartitem"', after=True) as gate:
                reached, release = gate
                sweeper = _spawn("first", sweep, outcome)
                self.assertTrue(reached.wait(timeout=20), outcome)
                lookup_gate[1].set()
                _settle(adder, pids)
                release.set()
                sweeper.join(timeout=30)
                adder.join(timeout=30)

        self.assertEqual(outcome, {"first": "swept", "add": (201, None)})
        self.assertEqual(self._lines(cart), [(None, 3)])

    def _stale_guest_cart(self):
        client, cart = self._guest_cart()
        Cart.objects.filter(pk=cart.pk).update(
            updated_at=timezone.now() - timedelta(days=40)
        )
        return client, cart

    def _prune(self):
        out = StringIO()
        call_command("prune_carts", stdout=out)
        return out.getvalue().strip()

    def test_prune_skips_a_cart_an_add_is_writing(self):
        client, cart = self._stale_guest_cart()
        add = self._request(client, "post", CART_URL, self._add_body(1))
        outcome = {}

        with paused_at_sql('INSERT INTO "cart_cartitem"', after=True) as gate:
            reached, release = gate
            adder = _spawn("first", add, outcome)
            self.assertTrue(reached.wait(timeout=20), outcome)
            pruner = _spawn("second", self._prune, outcome)
            pruner.join(timeout=10)
            finished_while_parked = not pruner.is_alive()
            release.set()
            adder.join(timeout=30)
            pruner.join(timeout=30)

        self.assertTrue(finished_while_parked, "prune waited for the writer")
        self.assertEqual(
            outcome,
            {
                "first": (201, None),
                "second": "Deleted 0 empty anonymous cart(s) older than 30 day(s).",
            },
        )
        self.assertEqual(self._lines(cart), [(None, 1)])

    def test_prune_keeps_a_cart_filled_before_it_took_the_lock(self):
        client, cart = self._stale_guest_cart()
        add = self._request(client, "post", CART_URL, self._add_body(1))

        with paused_at_sql("FOR UPDATE SKIP LOCKED") as gate:
            pruned, response = self._interleave(gate, self._prune, add)

        self.assertEqual(response, (201, None))
        self.assertEqual(
            pruned, "Deleted 0 empty anonymous cart(s) older than 30 day(s)."
        )
        self.assertEqual(self._lines(cart), [(None, 1)])
