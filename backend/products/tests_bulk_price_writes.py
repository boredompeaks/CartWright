"""Bulk price writes: literal query budgets, effect parity and lock hold."""

import threading
from decimal import Decimal
from functools import partial
from unittest import mock

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Group, User
from django.contrib.contenttypes.models import ContentType
from django.db import close_old_connections, connection, transaction
from django.db.models.signals import post_save, pre_save
from django.test import RequestFactory, TransactionTestCase, tag
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from common.audit import log_api_actions
from common.models import AuditEvent
from common.roles import ROLE_CATALOGUE
from common.testing import ApiTestCase
from products import catalogue
from products import views as products_views
from products.models import Product, ProductVariant

URL = "/api/v1/admin/products/bulk-price/"
BUDGET_VARIANT = 13


def _actor():
    user = User.objects.create_user(
        username="bulk-writer", password="S3cure-Passphrase!", is_staff=True
    )
    user.groups.add(Group.objects.get_or_create(name=ROLE_CATALOGUE)[0])
    return user


def _product(name, *variants, price="10.00", slug=None):
    product = Product.objects.create(
        name=name,
        slug=slug or name.lower(),
        description="d",
        price=Decimal(price),
        size=50,
        category="Floral",
    )
    for index, (variant_price, active) in enumerate(variants):
        ProductVariant.objects.create(
            product=product,
            name=f"v{index}",
            price=None if variant_price is None else Decimal(variant_price),
            stock=3,
            is_active=active,
        )
    return product


def _body(*pairs):
    return {"items": [{"product_id": p.pk, "price": price} for p, price in pairs]}


class _BulkPriceCase(ApiTestCase):
    def setUp(self):
        self.client.force_authenticate(_actor())

    def post(self, body):
        return self.client.post(URL, body, format="json")


@tag("products")
class BulkPriceQueryBudgetTests(_BulkPriceCase):
    def setUp(self):
        super().setUp()
        if connection.vendor != "postgresql":
            self.skipTest("the budgets count PostgreSQL's advisory lock queries")
        # Cached per process, so the count would depend on test order.
        ContentType.objects.get_for_model(Product)

    def _count(self, products):
        body = _body(*[(product, "12.34") for product in products])
        with CaptureQueriesContext(connection) as captured:
            response = self.post(body)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["updated"]), len(products))
        return len(captured)

    def test_one_variant_item(self):
        self.assertEqual(self._count([_product("one", ("5.00", True))]), BUDGET_VARIANT)

    def test_hundred_variant_items_cost_a_constant(self):
        products = [_product(f"p{i}", ("5.00", True)) for i in range(100)]
        self.assertEqual(self._count(products), BUDGET_VARIANT)


@tag("products")
class BulkPriceEffectParityTests(_BulkPriceCase):
    """Literal oracle for every row effect of a mixed batch."""

    def setUp(self):
        super().setUp()
        self.sole = _product("sole", ("5.00", True), ("1.00", False), price="7.00")
        self.unpriced = _product("unpriced", (None, True), price="8.00")
        self.same = _product("same", ("4.00", True), price="9.00")
        self.slugless = _product("Slug Less", ("2.00", True), price="2.00")
        Product.objects.filter(pk=self.slugless.pk).update(slug=None)
        self.batch = [
            (self.same, "4"),
            (self.slugless, "3.00"),
            (self.sole, "6.00"),
            (self.unpriced, "2.25"),
        ]
        self.events_before = AuditEvent.objects.count()

    def test_rows_response_audit_signals_and_invalidation(self):
        saved = []

        def record(signal, sender, instance, raw, using, update_fields, **kwargs):
            saved.append(
                (
                    "created" in kwargs and not kwargs["created"],
                    sender.__name__,
                    instance.pk,
                    raw,
                    using,
                    update_fields and set(update_fields),
                )
            )

        stamps = dict(ProductVariant.objects.values_list("pk", "updated_at"))
        for model in (Product, ProductVariant):
            for signal in (pre_save, post_save):
                signal.connect(record, sender=model)
                self.addCleanup(signal.disconnect, record, sender=model)

        with mock.patch.object(catalogue, "_safe_bump_catalogue_version") as bump:
            with self.captureOnCommitCallbacks(execute=True):
                with self.assertLogs("common.audit", "INFO") as logged:
                    response = self.post(_body(*self.batch))

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data,
            {
                "updated": [
                    {"product_id": self.same.pk, "price": "4.00"},
                    {"product_id": self.slugless.pk, "price": "3.00"},
                    {"product_id": self.sole.pk, "price": "6.00"},
                    {"product_id": self.unpriced.pk, "price": "2.25"},
                ]
            },
        )
        columns = ("slug", "price", "has_variants", "has_active_variants")
        self.assertEqual(
            list(
                Product.objects.order_by("pk").values_list(
                    *columns, "variant_min_price"
                )
            ),
            [
                ("sole", Decimal("7.00"), True, True, Decimal("6.00")),
                ("unpriced", Decimal("8.00"), True, True, Decimal("2.25")),
                ("same", Decimal("9.00"), True, True, Decimal("4.00")),
                ("slug-less", Decimal("2.00"), True, True, Decimal("3.00")),
            ],
        )
        self.assertEqual(
            list(
                ProductVariant.objects.order_by("pk").values_list(
                    "price", "stock", "is_active"
                )
            ),
            [
                (Decimal("6.00"), 3, True),
                (Decimal("1.00"), 3, False),
                (Decimal("2.25"), 3, True),
                (Decimal("4.00"), 3, True),
                (Decimal("3.00"), 3, True),
            ],
        )
        self.assertEqual(
            dict(ProductVariant.objects.values_list("pk", "updated_at")), stamps
        )

        def change(before, after):
            return [{"field": "price", "before": before, "after": after}]

        events = AuditEvent.objects.order_by("pk")[self.events_before :]
        self.assertEqual(
            [
                (
                    e.detail["object_id"],
                    e.detail["object_repr"],
                    e.detail.get("changes"),
                )
                for e in events
            ],
            [
                (str(self.same.pk), "same", None),
                (str(self.slugless.pk), "Slug Less", change("2.00", "3.00")),
                (str(self.sole.pk), "sole", change("5.00", "6.00")),
                (str(self.unpriced.pk), "unpriced", change(None, "2.25")),
            ],
        )
        self.assertEqual(
            {(e.event_type, e.category, e.source, e.actor.username) for e in events},
            {("catalogue.updated", "catalogue", "api", "bulk-writer")},
        )
        self.assertTrue(all(e.request_id and e.created_at for e in events))
        details = [
            f"'object_id': '{self.same.pk}', 'object_repr': 'same'}}",
            f"'object_id': '{self.slugless.pk}', 'object_repr': 'Slug Less', "
            "'changes': [{'field': 'price', 'before': '2.00', 'after': '3.00'}]}",
            f"'object_id': '{self.sole.pk}', 'object_repr': 'sole', 'changes': "
            "[{'field': 'price', 'before': '5.00', 'after': '6.00'}]}",
            f"'object_id': '{self.unpriced.pk}', 'object_repr': 'unpriced', "
            "'changes': [{'field': 'price', 'before': None, 'after': '2.25'}]}",
        ]
        self.assertEqual(
            [record.getMessage() for record in logged.records],
            [
                f"audit catalogue.updated id={event.pk} actor=bulk-writer "
                f"order=None request_id={event.request_id} detail="
                f"{{'action': 'updated', 'model': 'products.product', {detail}"
                for event, detail in zip(events, details, strict=True)
            ],
        )
        order = [str(product.pk) for product, _ in self.batch]
        self.assertEqual(
            list(
                LogEntry.objects.order_by("pk").values_list(
                    "object_id", "action_flag", "change_message"
                )
            ),
            [(pk, 2, "Updated via API.") for pk in order],
        )
        variant_ids = list(
            ProductVariant.objects.filter(is_active=True).values_list("pk", flat=True)
        )
        rows = [("Product", product.pk, None) for product, _ in self.batch]
        rows += [("ProductVariant", pk, {"price"}) for pk in variant_ids]
        self.assertCountEqual(
            saved,
            [
                (post, name, pk, False, "default", fields)
                for name, pk, fields in rows
                for post in (False, True)
            ],
        )
        self.assertEqual(bump.call_count, 8)

    def test_a_frozen_price_is_refused_by_the_bulk_writer(self):
        self.sole.price = Decimal("1.00")
        with self.assertRaisesMessage(ValueError, "frozen once variants exist"):
            Product.bulk_save_prices([self.sole], [self.sole])
        self.sole.refresh_from_db()
        self.assertEqual(self.sole.price, Decimal("7.00"))

    def test_a_one_pass_iterable_of_variants_is_written(self):
        variant = self.sole.variants.get(is_active=True)
        variant.price = Decimal("3.00")
        ProductVariant.objects.bulk_reprice(row for row in [variant])
        variant.refresh_from_db()
        self.assertEqual(variant.price, Decimal("3.00"))

    def test_an_actorless_request_logs_no_admin_entry(self):
        log_api_actions(RequestFactory().post(URL), [self.sole], 2, "x")
        self.assertEqual(LogEntry.objects.count(), 0)

    def test_refusals_in_the_middle_write_nothing(self):
        multi = _product("multi", ("1.00", True), ("2.00", True))
        retired = _product("retired", ("1.00", False))
        route = (
            "Price can only be set directly when the product has exactly one "
            "active variant; set variant prices instead."
        )
        head, tail = (self.slugless, "20.00"), (self.sole, "20.00")
        cases = [
            ((multi, "3.00"), f"items[1].price: {route}"),
            ((retired, "3.00"), f"items[1].price: {route}"),
            (
                (self.same, "1.234"),
                "items[1].price: Ensure that there are no more than 2 decimal places.",
            ),
            ((self.same, None), "items[1].price: This field may not be null."),
            (head, "items[1].product_id duplicates an earlier item"),
        ]
        prices = list(ProductVariant.objects.order_by("pk").values_list("price"))
        for middle, message in cases:
            with self.subTest(message=message):
                response = self.post(_body(head, middle, tail))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["error"], message)
        self.slugless.refresh_from_db()
        self.assertEqual(self.slugless.price, Decimal("2.00"))
        self.assertEqual(
            list(ProductVariant.objects.order_by("pk").values_list("price")), prices
        )
        self.assertEqual(AuditEvent.objects.count(), self.events_before)
        self.assertEqual(LogEntry.objects.count(), 0)


@tag("products")
class SingleAndBulkPriceDifferentialTests(_BulkPriceCase):
    """Product-level price writes are rejected; variant price paths must agree.

    The cutover removed the product-level price write entirely: every shape and
    price rejects a product-level PATCH/PUT with the same 400. Where a product
    has a single active variant, a nested variant price write and the bulk
    endpoint must produce one outcome; where there is no single active
    destination the bulk endpoint refuses the row.
    """

    REJECTION = "This field is not accepted on the product; set it on a variant."
    ROUTE = (
        "Price can only be set directly when the product has exactly one "
        "active variant; set variant prices instead."
    )
    SHAPES = {
        "variantless": (),
        "sole": (("5.00", True),),
        "retired_first": (("1.00", False), ("5.00", True)),
        "retired_last": (("5.00", True), ("1.00", False)),
        "unpriced": ((None, True),),
        "multi": (("1.00", True), ("2.00", True)),
        "all_retired": (("1.00", False),),
    }
    PRICES = (
        "0",
        "0.01",
        "0.99",
        "1.00",
        "5.00",
        "12.34",
        " 7 ",
        "007.10",
        "1e2",
        "99999999.99",
        "100000000",
        "1.234",
        "-1.00",
        "abc",
        None,
    )

    def _state(self, product):
        product.refresh_from_db()
        return (
            product.price,
            product.variant_min_price,
            product.has_variants,
            product.has_active_variants,
            list(product.variants.order_by("pk").values_list("price", "is_active")),
        )

    def _observe(self, product, send):
        signals = []

        def record(signal, sender, update_fields, **kwargs):
            fields = update_fields and sorted(update_fields)
            signals.append((signal is post_save, sender.__name__, fields))

        for model in (Product, ProductVariant):
            for signal in (pre_save, post_save):
                signal.connect(record, sender=model)
                self.addCleanup(signal.disconnect, record, sender=model)
        seen = AuditEvent.objects.count()
        try:
            response = send()
        except Exception as exc:
            response = type(exc).__name__
        for model in (Product, ProductVariant):
            for signal in (pre_save, post_save):
                signal.disconnect(record, sender=model)
        audit = [
            event.detail.get("changes")
            for event in AuditEvent.objects.order_by("pk")[seen:]
        ]
        return response, (self._state(product), sorted(signals, key=repr), audit)

    @staticmethod
    def _active_index(shape):
        active = [index for index, (_, flag) in enumerate(shape) if flag]
        return active[0] if len(active) == 1 else None

    def _nested_payload(self, product, shape, price):
        rows = list(product.variants.order_by("pk"))
        target = self._active_index(shape)
        if target is None:
            target = 0
        payload = []
        for index, row in enumerate(rows):
            entry = {"name": row.name}
            if index == target:
                entry["price"] = price
            payload.append(entry)
        return payload

    def test_product_level_price_write_is_rejected_for_every_shape_and_price(self):
        cases = [(shape, price) for shape in self.SHAPES for price in self.PRICES]
        for number, (shape, price) in enumerate(cases):
            with self.subTest(method="patch", shape=shape, price=price):
                product = _product(f"patch{number}", *self.SHAPES[shape])
                response, effects = self._observe(
                    product,
                    partial(
                        self.client.patch,
                        f"/api/v1/store/products/{product.slug}/",
                        {"price": price},
                        format="json",
                    ),
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["details"]["price"], [self.REJECTION])
                self.assertEqual(effects, (self._state(product), [], []))
            with self.subTest(method="put", shape=shape, price=price):
                product = _product(f"put{number}", *self.SHAPES[shape])
                response, effects = self._observe(
                    product,
                    partial(
                        self.client.put,
                        f"/api/v1/store/products/{product.slug}/",
                        {
                            "name": product.name,
                            "description": product.description,
                            "category": product.category,
                            "price": price,
                        },
                        format="json",
                    ),
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["details"]["price"], [self.REJECTION])
                self.assertEqual(effects, (self._state(product), [], []))

    def test_single_variant_price_write_and_bulk_price_have_one_outcome(self):
        shapes = {
            name: variants
            for name, variants in self.SHAPES.items()
            if self._active_index(variants) is not None
        }
        cases = [(shape, price) for shape in shapes for price in self.PRICES]
        for number, (shape, price) in enumerate(cases):
            with self.subTest(shape=shape, price=price):
                single = _product(f"single{number}", *shapes[shape])
                bulk = _product(f"bulk{number}", *shapes[shape])
                one, _ = self._observe(
                    single,
                    partial(
                        self.client.patch,
                        f"/api/v1/store/products/{single.slug}/",
                        {
                            "variants": self._nested_payload(
                                single, shapes[shape], price
                            )
                        },
                        format="json",
                    ),
                )
                many, _ = self._observe(bulk, partial(self.post, _body((bulk, price))))
                if price is None:
                    # A variant price may be cleared (NULL); the bulk price
                    # writer only sets a concrete price and rejects NULL.
                    target = self._active_index(shapes[shape])
                    self.assertEqual(one.status_code, 200)
                    self.assertIsNone(one.data["price"])
                    self.assertIsNone(one.data["variants"][target]["price"])
                    self.assertEqual(many.status_code, 400)
                    self.assertEqual(
                        many.data["error"],
                        "items[0].price: This field may not be null.",
                    )
                    expected = [
                        (
                            None
                            if index == target
                            else None
                            if value is None
                            else Decimal(value),
                            active,
                        )
                        for index, (value, active) in enumerate(shapes[shape])
                    ]
                    self.assertEqual(
                        self._state(single),
                        (Decimal("10.00"), None, True, True, expected),
                    )
                    initial = [
                        (
                            None if value is None else Decimal(value),
                            active,
                        )
                        for value, active in shapes[shape]
                    ]
                    active_prices = [
                        Decimal(value)
                        for value, active in shapes[shape]
                        if active and value is not None
                    ]
                    self.assertEqual(
                        self._state(bulk),
                        (
                            Decimal("10.00"),
                            min(active_prices) if active_prices else None,
                            True,
                            True,
                            initial,
                        ),
                    )
                    continue
                self.assertEqual(one.status_code, many.status_code)
                if one.status_code == 200:
                    self.assertEqual(
                        one.data["price"], many.data["updated"][0]["price"]
                    )
                    self.assertEqual(self._state(single), self._state(bulk))
                else:
                    target = self._active_index(shapes[shape])
                    message = one.data["variants"][target]["price"][0]
                    self.assertEqual(many.data["error"], f"items[0].price: {message}")
                    self.assertEqual(self._state(single), self._state(bulk))

    def test_bulk_price_refuses_shapes_without_a_single_active_destination(self):
        shapes = {
            name: variants
            for name, variants in self.SHAPES.items()
            if self._active_index(variants) is None
        }
        number = 0
        for shape, variants in shapes.items():
            for price in self.PRICES:
                number += 1
                with self.subTest(shape=shape, price=price):
                    control = _product(f"control{number}", ("5.00", True))
                    expected, _ = self._observe(
                        control, partial(self.post, _body((control, price)))
                    )
                    product = _product(f"refuse{number}", *variants)
                    before = self._state(product)
                    many, effects = self._observe(
                        product, partial(self.post, _body((product, price)))
                    )
                    self.assertEqual(many.status_code, 400)
                    if expected.status_code == 400:
                        self.assertEqual(many.data["error"], expected.data["error"])
                    else:
                        self.assertEqual(
                            many.data["error"], f"items[0].price: {self.ROUTE}"
                        )
                    self.assertEqual(effects, (before, [], []))


@tag("products")
class BulkPriceLockHoldTests(TransactionTestCase):
    """A capture-shaped locker gets its rows within its own lock_timeout."""

    def test_capture_shaped_locker_succeeds_behind_a_full_batch(self):
        if connection.vendor != "postgresql":
            self.skipTest("row locks need PostgreSQL")
        actor = _actor()
        products = [_product(f"c{i}", ("5.00", True)) for i in range(100)]
        ids = [product.pk for product in products]
        locks_held, probed = threading.Barrier(2), threading.Barrier(2)
        results = {}
        apply_prices = products_views._apply_bulk_prices

        def park_once(*args):
            results["parked"] = True
            locks_held.wait(timeout=30)
            probed.wait(timeout=30)
            return apply_prices(*args)

        def bulk():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(actor)
                response = client.post(
                    URL,
                    _body(*[(product, "12.00") for product in products]),
                    format="json",
                )
                results["bulk"] = response.status_code
            finally:
                connection.close()

        def lock_rows(model, field, **options):
            list(
                model.objects.select_for_update(no_key=True, **options)
                .filter(**{f"{field}__in": ids})
                .order_by("id")
            )

        def lock_as_capture():
            lock_rows(Product, "pk")
            lock_rows(ProductVariant, "product_id")

        def capture():
            close_old_connections()
            try:
                locks_held.wait(timeout=30)
                for model, field in ((Product, "pk"), (ProductVariant, "product_id")):
                    try:
                        with transaction.atomic():
                            lock_rows(model, field, nowait=True)
                    except Exception as exc:
                        results[model.__name__] = type(exc).__name__
                probed.wait(timeout=30)
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '3s'")
                    lock_as_capture()
                results["capture"] = "locked"
            except Exception as exc:
                results["capture"] = str(exc)
            finally:
                connection.close()

        with mock.patch.object(products_views, "_apply_bulk_prices", park_once):
            threads = [threading.Thread(target=t) for t in (bulk, capture)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)

        self.assertEqual(
            results,
            {
                "parked": True,
                "Product": "OperationalError",
                "ProductVariant": "OperationalError",
                "bulk": 200,
                "capture": "locked",
            },
        )
        self.assertEqual(ProductVariant.objects.filter(price="12.00").count(), 100)
