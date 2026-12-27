import csv
import io
from decimal import Decimal

from django.contrib import admin
from django.core.files.storage import default_storage
from django.db import connection
from django.http import HttpResponseRedirect, StreamingHttpResponse
from django.test import RequestFactory, SimpleTestCase, tag
from django.test.utils import CaptureQueriesContext
from storages.backends.s3 import S3Storage

from backoffice.export import (
    EXPORT_OFFLOAD_THRESHOLD,
    csv_stream_response,
    export_csv_response_or_offload,
    is_object_storage,
    iter_csv,
)
from backoffice.timezones import format_export_datetime, fresh_site_timezone
from common.testing import ApiTestCase
from orders.admin import OrderAdmin
from orders.models import Order
from products.admin import ProductAdmin
from products.models import Product, ProductVariant


def make_order(
    user=None,
    *,
    status="confirmed",
    total="100.00",
    discount="0.00",
    coupon=None,
    guest_email="",
):
    return Order.objects.create(
        user=user,
        guest_email=guest_email,
        guest_token=f"token-{guest_email}" if guest_email else None,
        full_name="Export Fixture",
        phone="9876543210",
        address="1 Export Way",
        city="Mumbai",
        state="Maharashtra",
        pincode="400001",
        status=status,
        total_amount=Decimal(total),
        discount_amount=Decimal(discount),
        coupon=coupon,
    )


class StubObjectStorage:
    is_object_store = True

    def __init__(self, fail=False):
        self.fail = fail
        self.saved = []

    def save(self, name, content):
        if self.fail:
            raise RuntimeError("bucket unavailable")
        self.saved.append((name, content.read()))
        return name

    def url(self, name):
        return f"https://storage.example/{name}?sig=test"


class PlainStorage:
    def __init__(self):
        self.saved = []

    def save(self, name, content):
        self.saved.append((name, content.read()))
        return name

    def url(self, name):
        return f"https://storage.example/{name}"


def response_body(response):
    if hasattr(response, "streaming_content"):
        return b"".join(response.streaming_content)
    return response.content


def parse_csv(response):
    return list(csv.reader(io.StringIO(response_body(response).decode())))


class CsvStreamingTests(SimpleTestCase):
    def test_iter_csv_quotes_commas_quotes_and_newlines(self):
        header = ["a", "b"]
        rows = [["x,y", 'q"z'], ["line\nbreak", 2]]
        parsed = list(csv.reader(iter_csv(header, rows)))
        self.assertEqual(parsed, [["a", "b"], ["x,y", 'q"z'], ["line\nbreak", "2"]])

    def test_stream_response_is_streaming_and_lazy(self):
        consumed = []

        def rows():
            consumed.append("row")
            yield ["1", "2"]

        response = csv_stream_response("products.csv", ["id", "name"], rows())
        self.assertIsInstance(response, StreamingHttpResponse)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="products.csv"'
        )
        self.assertEqual(consumed, [])
        body = b"".join(response.streaming_content).decode()
        self.assertEqual(
            list(csv.reader(io.StringIO(body))), [["id", "name"], ["1", "2"]]
        )
        self.assertEqual(consumed, ["row"])

    def test_filename_is_sanitized(self):
        response = csv_stream_response('../../ev"il.csv', ["a"], [])
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="ev_il.csv"'
        )


@tag("e2e")
class ExportOffloadTests(SimpleTestCase):
    def test_is_object_storage_recognizes_s3_and_duck_typed_stubs(self):
        self.assertTrue(is_object_storage(object.__new__(S3Storage)))
        self.assertTrue(is_object_storage(StubObjectStorage()))
        self.assertFalse(is_object_storage(PlainStorage()))
        self.assertFalse(is_object_storage(default_storage))

    def test_offload_above_threshold_saves_and_redirects(self):
        storage = StubObjectStorage()
        rows = [["pii@example.com", "1"], ["two", "2"]]
        response = export_csv_response_or_offload(
            filename="orders.csv",
            header=["customer", "n"],
            rows=rows,
            storage=storage,
            row_count_hint=2,
            offload_threshold=2,
        )
        self.assertIsInstance(response, HttpResponseRedirect)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(storage.saved), 1)
        key, data = storage.saved[0]
        self.assertRegex(key, r"^exports/[0-9a-f]{32}\.csv$")
        self.assertEqual(
            response["Location"], f"https://storage.example/{key}?sig=test"
        )
        parsed = list(csv.reader(io.StringIO(data.decode())))
        self.assertEqual(parsed, [["customer", "n"], *rows])

    def test_default_threshold_is_5000(self):
        self.assertEqual(EXPORT_OFFLOAD_THRESHOLD, 5000)

    def test_below_threshold_streams_without_saving(self):
        storage = StubObjectStorage()
        response = export_csv_response_or_offload(
            filename="orders.csv",
            header=["customer"],
            rows=[["only"]],
            storage=storage,
            row_count_hint=1,
            offload_threshold=2,
        )
        self.assertIsInstance(response, StreamingHttpResponse)
        self.assertEqual(storage.saved, [])
        self.assertEqual(parse_csv(response), [["customer"], ["only"]])

    def test_non_object_storage_streams_without_saving(self):
        storage = PlainStorage()
        response = export_csv_response_or_offload(
            filename="orders.csv",
            header=["customer"],
            rows=[["only"]],
            storage=storage,
            row_count_hint=10,
            offload_threshold=2,
        )
        self.assertIsInstance(response, StreamingHttpResponse)
        self.assertEqual(storage.saved, [])
        self.assertEqual(parse_csv(response), [["customer"], ["only"]])

    def test_storage_failure_falls_back_to_streaming_without_pii_in_log(self):
        storage = StubObjectStorage(fail=True)
        calls = []

        def rows():
            calls.append(1)
            yield ["secret@example.com", "1"]
            yield ["other", "2"]

        with self.assertLogs("backoffice.export", level="WARNING") as logs:
            response = export_csv_response_or_offload(
                filename="orders.csv",
                header=["customer", "n"],
                rows=rows,
                storage=storage,
                row_count_hint=2,
                offload_threshold=2,
            )
        self.assertIsInstance(response, StreamingHttpResponse)
        self.assertEqual(
            parse_csv(response),
            [["customer", "n"], ["secret@example.com", "1"], ["other", "2"]],
        )
        self.assertEqual(len(calls), 2)
        output = "\n".join(logs.output)
        self.assertIn("CSV export offload failed", output)
        self.assertNotIn("secret@example.com", output)


@tag("e2e")
class AdminProductExportTests(ApiTestCase):
    def setUp(self):
        self.admin = ProductAdmin(Product, admin.site)
        self.request = RequestFactory().post("/admin/products/product/")
        self.request.user = self.make_user("exporter")

    def _export(self, products):
        queryset = Product.objects.filter(pk__in=[p.pk for p in products])
        with CaptureQueriesContext(connection) as ctx:
            response = self.admin.export_csv(self.request, queryset)
            body = response_body(response)
        return response, body.decode(), len(ctx.captured_queries)

    def test_query_count_is_constant_regardless_of_row_count(self):
        small = [self.make_product(name=f"Small {i}", stock=2) for i in range(2)]
        large = [self.make_product(name=f"Large {i}", stock=3) for i in range(12)]

        _, small_body, small_queries = self._export(small)
        self.assertEqual(len(list(csv.reader(io.StringIO(small_body)))), 3)
        with self.assertNumQueries(small_queries):
            response = self.admin.export_csv(
                self.request, Product.objects.filter(pk__in=[p.pk for p in large])
            )
            body = response_body(response).decode()
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertEqual(len(list(csv.reader(io.StringIO(body)))), 13)
        self.assertLessEqual(small_queries, 4)

    def test_export_rows_are_variant_authoritative_and_store_timezone_dated(self):
        product = self.make_product(
            name="Rose, Gold", price="499.99", stock=10, category="Floral"
        )
        ProductVariant.objects.create(
            product=product,
            name="Active",
            sku=f"ACTIVE-{product.pk}",
            price=Decimal("300.00"),
            stock=4,
            size_value=Decimal("50.00"),
            size_unit="ml",
            weight_grams=120,
        )
        ProductVariant.objects.create(
            product=product,
            name="Retired",
            sku=f"RETIRED-{product.pk}",
            price=Decimal("1.00"),
            stock=99,
            is_active=False,
        )
        response, body, _ = self._export([product])
        self.assertIsInstance(response, StreamingHttpResponse)
        parsed = list(csv.reader(io.StringIO(body)))
        self.assertEqual(
            parsed[0],
            [
                "product_id",
                "product_name",
                "product_slug",
                "product_category",
                "product_is_active",
                "variant_id",
                "variant_name",
                "variant_sku",
                "variant_price",
                "variant_stock",
                "variant_size_value",
                "variant_size_unit",
                "variant_weight_grams",
                "variant_is_active",
                "created_at",
            ],
        )
        self.assertEqual(len(parsed), 4)  # header + three variant rows
        tz = fresh_site_timezone()
        stamped = format_export_datetime(product.created_at, tz)
        default = product.variants.get(name="Default")
        active = product.variants.get(name="Active")
        self.assertEqual(
            parsed[1],
            [
                str(product.id),
                "Rose, Gold",
                product.slug,
                "Floral",
                "True",
                str(default.id),
                "Default",
                default.sku,
                "499.99",
                "10",
                "",
                "",
                "",
                "True",
                stamped,
            ],
        )
        self.assertEqual(
            parsed[2],
            [
                str(product.id),
                "Rose, Gold",
                product.slug,
                "Floral",
                "True",
                str(active.id),
                "Active",
                f"ACTIVE-{product.pk}",
                "300.00",
                "4",
                "50.00",
                "ml",
                "120",
                "True",
                stamped,
            ],
        )
        self.assertEqual(parsed[3][6], "Retired")
        self.assertEqual(parsed[3][13], "False")
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="products.csv"'
        )

    def test_variantless_product_yields_no_variant_rows(self):
        product = Product.objects.create(
            name="Legacy",
            description="No variant rows.",
            price=Decimal("25.50"),
            size=30,
            stock=7,
            category="Classic",
        )
        _, body, _ = self._export([product])
        parsed = list(csv.reader(io.StringIO(body)))
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0][0], "product_id")


@tag("e2e")
class AdminOrderExportTests(ApiTestCase):
    def setUp(self):
        self.admin = OrderAdmin(Order, admin.site)
        self.request = RequestFactory().post("/admin/orders/order/")
        self.request.user = self.make_user("orders-exporter")
        self.buyer = self.make_user("order-buyer")

    def _export(self, orders):
        queryset = Order.objects.filter(pk__in=[o.pk for o in orders])
        with CaptureQueriesContext(connection) as ctx:
            response = self.admin.export_csv(self.request, queryset)
            body = response_body(response)
        return response, body.decode(), len(ctx.captured_queries)

    def test_query_count_is_constant_regardless_of_row_count(self):
        coupon = self.make_coupon(code="SAVE10")
        small = [make_order(self.buyer, coupon=coupon) for _ in range(2)]
        large = [make_order(self.buyer, coupon=coupon) for _ in range(12)]
        large.append(make_order(status="pending", guest_email="g@example.com"))

        _, small_body, small_queries = self._export(small)
        self.assertEqual(len(list(csv.reader(io.StringIO(small_body)))), 3)
        with self.assertNumQueries(small_queries):
            response = self.admin.export_csv(
                self.request, Order.objects.filter(pk__in=[o.pk for o in large])
            )
            body = response_body(response).decode()
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertEqual(len(list(csv.reader(io.StringIO(body)))), 14)
        self.assertLessEqual(small_queries, 3)

    def test_export_values_match_previous_columns(self):
        coupon = self.make_coupon(code="SAVE10")
        order = make_order(
            self.buyer,
            status="confirmed",
            total="100.00",
            discount="10.00",
            coupon=coupon,
        )
        guest = make_order(
            status="pending", total="55.50", guest_email="guest@example.com"
        )
        _, body, _ = self._export([order, guest])
        parsed = list(csv.reader(io.StringIO(body)))
        self.assertEqual(
            parsed[0],
            ["id", "customer", "status", "total", "discount", "coupon", "created_at"],
        )
        rows = {row[0]: row for row in parsed[1:]}
        self.assertEqual(
            rows[str(order.id)],
            [
                str(order.id),
                "order-buyer",
                "confirmed",
                "100.00",
                "10.00",
                "SAVE10",
                str(order.created_at),
            ],
        )
        self.assertEqual(
            rows[str(guest.id)],
            [
                str(guest.id),
                "guest@example.com",
                "pending",
                "55.50",
                "0.00",
                "",
                str(guest.created_at),
            ],
        )

    def test_export_through_admin_action_post_still_streams(self):
        order = make_order(self.buyer, status="confirmed", total="250.00")
        root = self.make_user("export-root", password="S3cure-Passphrase!")
        root.is_superuser = True
        root.is_staff = True
        root.save(update_fields=["is_superuser", "is_staff"])
        self.client.force_login(root)
        response = self.client.post(
            "/admin/orders/order/",
            {"action": "export_csv", "_selected_action": [str(order.pk)]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")
        body = response.content.decode()
        self.assertIn("id,customer,status,total,discount,coupon,created_at", body)
        self.assertIn(str(order.id), body)
