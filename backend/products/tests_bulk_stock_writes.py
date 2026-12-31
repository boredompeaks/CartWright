"""Bulk stock writes: flat query count, parity with adjust_stock, lock hold."""

import threading
from decimal import Decimal
from unittest import mock

from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Group, User
from django.contrib.contenttypes.models import ContentType
from django.db import close_old_connections, connection, transaction
from django.db.models.signals import post_save, pre_save
from django.test import RequestFactory, TransactionTestCase, tag
from rest_framework.test import APIClient

from common.models import AuditEvent, NotificationIntent
from common.roles import ROLE_INVENTORY
from common.testing import ApiTestCase
from orders.inventory import commit_order_sale
from orders.models import Order, OrderItem
from products import views as products_views
from products.models import Product, ProductVariant, RestockNotification, StockMovement

URL = "/api/v1/admin/products/bulk-stock/"
ADMIN_URL = "/admin/products/product/"
PASSWORD = "S3cure-Passphrase!"


def _inventory_user():
    user = User.objects.create_user("stock-writer", password=PASSWORD, is_staff=True)
    user.groups.add(Group.objects.get_or_create(name=ROLE_INVENTORY)[0])
    return user


def _product(name, *variants, stock=0):
    product = Product.objects.create(
        name=name,
        slug=name,
        description="d",
        price=Decimal("10.00"),
        size=50,
        stock=stock,
        category="Floral",
    )
    for index, (level, active) in enumerate(variants):
        ProductVariant.objects.create(
            product=product, name=f"v{index}", stock=level, is_active=active
        )
    return product


def _item(product, delta, variant=None):
    item = {"product_id": product.pk, "delta": delta, "reason": "correction"}
    if variant is not None:
        item["variant_id"] = product.variants.get(name=variant).pk
    return item


def _superuser_client(client):
    user = User.objects.create_superuser("stock-root", "r@example.com", PASSWORD)
    client.force_login(user)
    return user


def _post_admin(client, products, delta):
    return client.post(
        ADMIN_URL,
        {
            "action": "adjust_stock",
            "apply": "1",
            "delta": str(delta),
            "reason": "correction",
            "note": "count",
            "select_across": "0",
            "_selected_action": [str(product.pk) for product in products],
        },
        follow=True,
    )


@tag("products")
class BulkStockQueryCountTests(ApiTestCase):
    def setUp(self):
        self.client.force_authenticate(_inventory_user())
        # Cached per process, so the count would depend on test order.
        ContentType.objects.get_for_model(Product)

    def _count(self, call, status):
        queries = []

        def record(execute, sql, params, many, context):
            queries.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(record):
            response = call()
        self.assertEqual(response.status_code, status)
        return len(queries)

    def _items(self, tag, units):
        items = []
        for unit in range(units):
            name = f"{tag}{unit}"
            items += [
                _item(_product(f"{name}legacy"), 2),
                _item(_product(f"{name}back", (0, True)), 2),
                _item(_product(f"{name}out", (2, True)), -2),
                _item(_product(f"{name}hidden", (2, False)), 1),
            ]
        return items

    def test_api_count_does_not_grow_with_the_batch(self):
        small, large = self._items("s", 1), self._items("l", 20)

        def post(items):
            return lambda: self.client.post(URL, {"items": items}, format="json")

        self.assertEqual(self._count(post(small), 201), self._count(post(large), 201))

    def test_admin_count_does_not_grow_with_the_selection(self):
        self.client.force_authenticate(None)
        _superuser_client(self.client)
        small = [_product("admin-one", (0, True))]
        large = [_product(f"admin-{index}", (0, True)) for index in range(40)]
        # The first POST also pays for one-off session writes.
        _post_admin(self.client, [_product("admin-warm")], 1)

        def post(products):
            return lambda: _post_admin(self.client, products, 1)

        self.assertEqual(self._count(post(small), 200), self._count(post(large), 200))
        self.assertEqual(StockMovement.objects.count(), 42)


@tag("products")
class BulkStockParityTests(ApiTestCase):
    """The batch leaves what one ``adjust_stock`` call per item leaves."""

    def setUp(self):
        self.signals = []
        for signal in (pre_save, post_save):
            for sender in (Product, ProductVariant, StockMovement):
                signal.connect(self._record, sender=sender)
                self.addCleanup(signal.disconnect, self._record, sender=sender)

    def _record(self, sender, instance, signal, **kwargs):
        if sender is StockMovement:
            owner = (instance.product_id, instance.variant_id)
        else:
            owner = instance.pk
        self.signals.append(
            (
                "pre" if signal is pre_save else "post",
                sender.__name__,
                owner,
                sorted(kwargs["update_fields"] or ()),
                kwargs.get("created"),
            )
        )

    def _state(self, write):
        """Everything ``write`` leaves behind, then undo it."""
        with transaction.atomic():
            savepoint = transaction.savepoint()
            self.signals.clear()
            write()
            rows = {
                "signals": sorted(self.signals, key=repr),
                "movements": list(
                    StockMovement.objects.order_by("id").values_list(
                        "product_id",
                        "variant_id",
                        "delta",
                        "stock_after",
                        "reason",
                        "note",
                        "created_by_id",
                        "order_id",
                    )
                ),
                "products": list(
                    Product.objects.order_by("id").values_list(
                        "stock",
                        "restock_cycle",
                        "has_variants",
                        "has_active_variants",
                        "variant_min_price",
                    )
                ),
                "variants": list(
                    ProductVariant.objects.order_by("id").values_list("stock")
                ),
                "optins": [
                    (pk, stamp is None)
                    for pk, stamp in RestockNotification.objects.order_by(
                        "id"
                    ).values_list("id", "notified_at")
                ],
                "intents": sorted(
                    NotificationIntent.objects.values_list("event_type", "occurrence")
                ),
                "log": sorted(
                    LogEntry.objects.values_list(
                        "user_id",
                        "content_type_id",
                        "object_id",
                        "object_repr",
                        "action_flag",
                        "change_message",
                    )
                ),
                "audit": sorted(
                    AuditEvent.objects.values_list(
                        "category", "event_type", "actor_id", "source", "detail"
                    ),
                    key=repr,
                ),
            }
            transaction.savepoint_rollback(savepoint)
        return rows

    def _optin(self, product, spent=False):
        RestockNotification.objects.create(
            email=f"{product.slug}@example.com",
            product=product,
            notified_at=product.created_at if spent else None,
        )

    def test_mixed_api_batch(self):
        user = _inventory_user()
        self.client.force_authenticate(user)
        legacy = _product("legacy", stock=0)
        sole = _product("sole", (4, True))
        sold_out = _product("sold-out", (2, True))
        hidden = _product("hidden", (3, False), (5, True))
        restocked = _product("restocked", (0, True))
        # Sells out on the first item and comes back on the second.
        swap = _product("swap", (2, True), (0, True))
        # The variant-less row is not sold: its opt-in stays armed, unmailed.
        for product in (legacy, restocked, swap):
            self._optin(product)
        self._optin(sold_out, spent=True)
        items = [
            _item(swap, -2, "v0"),
            _item(legacy, 3),
            _item(restocked, 3),
            _item(sole, -1),
            _item(sold_out, -2),
            _item(hidden, -3, "v0"),
            _item(hidden, 1, "v1"),
            _item(swap, 4, "v1"),
        ]

        def one_by_one():
            for item in items:
                variant = item.get("variant_id")
                Product.objects.get(pk=item["product_id"]).adjust_stock(
                    user,
                    item["delta"],
                    item["reason"],
                    variant=variant and ProductVariant.objects.get(pk=variant),
                )

        def batch():
            response = self.client.post(URL, {"items": items}, format="json")
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(
                [
                    (row["product_id"], row["stock_after"], row["movement_id"])
                    for row in response.data["adjusted"]
                ],
                list(
                    StockMovement.objects.order_by("id").values_list(
                        "product_id", "stock_after", "id"
                    )
                ),
            )

        expected = self._state(one_by_one)
        self.assertEqual(len(expected["intents"]), 2)
        self.assertEqual(self._state(batch), expected)

    def test_admin_action_batch(self):
        user = _superuser_client(self.client)
        products = [_product("plain"), _product("varied", (0, True))]
        self._optin(products[1])
        model_admin = admin.site.get_model_admin(Product)
        request = RequestFactory().post(ADMIN_URL)
        request.user = user

        def one_by_one():
            for product in products:
                product = Product.objects.get(pk=product.pk)
                product.adjust_stock(user, 2, "correction", "count")
            model_admin.log_bulk_action(
                request, products, "Bulk action: stock adjusted (+2)."
            )

        def batch():
            _post_admin(self.client, products, 2)

        expected = self._state(one_by_one)
        self.assertEqual((len(expected["log"]), len(expected["audit"])), (2, 2))
        self.assertEqual(self._state(batch), expected)

    def test_refusals_name_the_first_bad_item_and_write_nothing(self):
        self.client.force_authenticate(_inventory_user())
        good = _product("good", (4, True))
        short = _product("short", (1, True))
        unknown = {"product_id": short.pk + 999, "delta": 1, "reason": "correction"}
        cases = (
            ([_item(good, 1), unknown], f"Product not found: {short.pk + 999}"),
            (
                [_item(good, 1), _item(short, -2), _item(good, 1)],
                "items[2] duplicates an earlier target",
            ),
            (
                [_item(good, 1), _item(short, -2)],
                "items[1]: stock adjustment refused",
            ),
        )
        for items, error in cases:
            with self.subTest(error=error):
                response = self.client.post(URL, {"items": items}, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["error"], error)
                self.assertEqual(StockMovement.objects.count(), 0)
                self.assertEqual(good.variants.get().stock, 4)

    def test_admin_selection_over_the_api_cap_is_refused(self):
        _superuser_client(self.client)
        limit = products_views.BULK_ITEMS_LIMIT
        products = [_product(f"cap-{index}") for index in range(limit + 1)]
        response = _post_admin(self.client, products, 1)
        self.assertContains(response, f"select at most {limit} products")
        self.assertEqual(StockMovement.objects.count(), 0)


@tag("products")
class BulkStockEdgeTests(ApiTestCase):
    def setUp(self):
        self.client.force_authenticate(_inventory_user())

    def _adjust(self, *items):
        response = self.client.post(URL, {"items": list(items)}, format="json")
        self.assertEqual(response.status_code, 201, response.data)

    def test_restocking_a_delisted_product_mails_nobody(self):
        listed = _product("listed", (0, True))
        delisted = _product("delisted", (0, True))
        Product.objects.filter(pk=delisted.pk).update(is_active=False)
        optins = {
            product: RestockNotification.objects.create(
                email=f"{product.slug}@example.com", product=product
            )
            for product in (listed, delisted)
        }

        self._adjust(_item(listed, 3), _item(delisted, 3))

        for optin in optins.values():
            optin.refresh_from_db()
        self.assertIsNotNone(optins[listed].notified_at)
        self.assertIsNone(optins[delisted].notified_at)
        self.assertEqual(
            list(NotificationIntent.objects.values_list("occurrence", flat=True)),
            [f"restock:{listed.pk}:1:{optins[listed].pk}"],
        )

    def test_inactive_variant_restock_is_ledgered_but_not_a_restock(self):
        product = _product("shelved", (2, True), (1, False))
        optin = RestockNotification.objects.create(
            email="shelved@example.com", product=product
        )

        self._adjust(_item(product, 3, "v1"))

        movement = StockMovement.objects.get()
        self.assertEqual(
            (movement.stock_after - movement.delta, movement.stock_after), (1, 4)
        )
        product.refresh_from_db()
        optin.refresh_from_db()
        self.assertEqual(product.restock_cycle, 0)
        self.assertIsNone(optin.notified_at)
        self.assertEqual(NotificationIntent.objects.count(), 0)

    def test_product_without_a_slug_stores_the_new_stock(self):
        product = _product("unslugged", stock=2)
        Product.objects.filter(pk=product.pk).update(slug="")

        self._adjust(_item(product, 5))

        product.refresh_from_db()
        self.assertEqual(product.stock, 7)


@tag("products")
class BulkStockSaleRaceTests(TransactionTestCase):
    """A sale that arrives while a batch is in flight waits, then subtracts."""

    def test_sale_during_a_batch_loses_no_update(self):
        if connection.vendor != "postgresql":
            self.skipTest("row locks need PostgreSQL")
        actor = _inventory_user()
        first, second = _product("race-a", (10, True)), _product("race-b", (10, True))
        order = Order.objects.create(
            user=User.objects.create_user("buyer", password=PASSWORD),
            full_name="Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("40.00"),
        )
        for product in (first, second):
            OrderItem.objects.create(
                order=order,
                product=product,
                variant=product.variants.get(),
                product_name=product.name,
                price=Decimal("10.00"),
                quantity=2,
                subtotal=Decimal("20.00"),
            )
        items = [_item(second, -3), _item(first, -3)]
        validated, sale_done = threading.Event(), threading.Event()
        results = {}
        write = Product.bulk_adjust_stock

        def park(*args, **kwargs):
            # The batch has read the stock it will write; hold it there.
            validated.set()
            results["sale_overtook"] = sale_done.wait(timeout=0.5)
            return write(*args, **kwargs)

        def bulk():
            client = APIClient()
            client.force_authenticate(actor)
            results["bulk"] = client.post(
                URL, {"items": items}, format="json"
            ).status_code

        def sale():
            validated.wait(timeout=30)
            commit_order_sale(Order.objects.get(pk=order.pk))
            sale_done.set()
            results["sale"] = "committed"

        def run(name, target):
            close_old_connections()
            try:
                target()
            except Exception as exc:
                results[name] = repr(exc)
            finally:
                connection.close()

        with mock.patch.object(Product, "bulk_adjust_stock", park):
            threads = [
                threading.Thread(target=run, args=(target.__name__, target))
                for target in (bulk, sale)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)

        self.assertEqual(
            results, {"sale_overtook": False, "bulk": 201, "sale": "committed"}
        )
        self.assertEqual(
            list(ProductVariant.objects.values_list("stock", flat=True)), [5, 5]
        )
