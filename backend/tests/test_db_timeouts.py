"""Pins for the Postgres session timeout policy (backpressure slice 1)."""

import json
import re
import time

from django.db import OperationalError, connection
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import path

from common.db_timeouts import (
    database_timeout_response,
    option_settings,
    sqlstate_of,
    timeouts_for_request,
    with_session_timeout_defaults,
)
from common.middleware import DatabaseTimeoutMiddleware, v1_path_for_legacy_path


def slow_product_list(request):
    """A catalogue-class view whose one statement outlives its 1500 ms cap."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_sleep(3)")
    return HttpResponse("unreachable")


urlpatterns = [path("api/v1/store/products/", slow_product_list)]


def _to_ms(raw):
    match = re.fullmatch(r"(\d+)(ms|s|min|h)?", str(raw).strip())
    assert match, f"unparsable Postgres timeout value: {raw!r}"
    factor = {"": 1, "ms": 1, "s": 1000, "min": 60000, "h": 3600000}[
        match.group(2) or ""
    ]
    return int(match.group(1)) * factor


class TimeoutPolicyTests(SimpleTestCase):
    def test_path_classes_match_the_design_table(self):
        cases = (
            # Catalogue reads: lowest budget.
            ("/api/v1/store/products/", "GET", (1500, 250)),
            ("/api/v1/store/products/rose-oil/", "GET", (1500, 250)),
            ("/api/v1/store/products/rose-oil/", "HEAD", (1500, 250)),
            # A write under the same prefix is not a catalogue read.
            (
                "/api/v1/store/products/rose-oil/restock-notifications/",
                "POST",
                None,
            ),
            # Cart and shipping quote.
            ("/api/v1/store/cart/", "GET", (3000, 1000)),
            ("/api/v1/store/cart/12/", "DELETE", (3000, 1000)),
            ("/api/v1/store/shipping/estimate/", "POST", (3000, 1000)),
            # Auth/account.
            ("/api/v1/account/login/", "POST", (3000, 1000)),
            ("/api/v1/account/addresses/", "GET", (3000, 1000)),
            # Money: checkout, payment create/verify, webhooks.
            ("/api/v1/store/orders/checkout/", "POST", (15000, 3000)),
            ("/api/v1/store/orders/payment/", "POST", (15000, 3000)),
            ("/api/v1/store/orders/payment/verify/", "POST", (15000, 3000)),
            ("/api/v1/webhooks/razorpay/", "POST", (15000, 3000)),
            # A carrier webhook is a webhook before it is a shipping path.
            (
                "/api/v1/store/shipping/webhooks/shiprocket/",
                "POST",
                (15000, 3000),
            ),
            # Admin order pages carry refund approve/reject: money.
            ("/admin/orders/refundrequest/", "POST", (15000, 3000)),
            ("/admin/orders/order/12/issue-refund/", "POST", (15000, 3000)),
            ("/api/v1/admin/orders/12/refund/", "POST", (15000, 3000)),
            # Unclassified: the global session defaults stay in force.
            ("/health/", "GET", None),
            ("/api/v1/admin/health/", "GET", None),
            ("/api/v1/admin/inventory/adjustments/", "POST", None),
            ("/api/v1/store/config/", "GET", None),
        )
        for url, method, expected in cases:
            with self.subTest(path=url, method=method):
                self.assertEqual(timeouts_for_request(url, method), expected)

    def test_legacy_api_aliases_get_the_same_class(self):
        cases = (
            ("/api/products/", "/api/v1/store/products/", "GET", (1500, 250)),
            ("/api/cart/", "/api/v1/store/cart/", "GET", (3000, 1000)),
            ("/api/accounts/login/", "/api/v1/account/login/", "POST", (3000, 1000)),
            (
                "/api/orders/checkout/",
                "/api/v1/store/orders/checkout/",
                "POST",
                (15000, 3000),
            ),
        )
        for legacy, v1, method, expected in cases:
            with self.subTest(legacy=legacy):
                self.assertEqual(v1_path_for_legacy_path(legacy), v1)
                self.assertEqual(timeouts_for_request(v1, method), expected)

    def test_global_defaults_are_the_documented_values(self):
        self.assertEqual(
            option_settings(with_session_timeout_defaults(None)),
            {
                "statement_timeout": "5000",
                "lock_timeout": "1000",
                "idle_in_transaction_session_timeout": "60000",
            },
        )

    def test_database_url_pairs_override_only_their_own_default(self):
        merged = with_session_timeout_defaults(
            "-c statement_timeout=30000 -c application_name=cartwright"
        )
        self.assertEqual(
            option_settings(merged),
            {
                "statement_timeout": "30000",
                "application_name": "cartwright",
                "lock_timeout": "1000",
                "idle_in_transaction_session_timeout": "60000",
            },
        )
        # An explicit zero (unbounded) is an override too, not a gap.
        self.assertEqual(
            option_settings(with_session_timeout_defaults("-c lock_timeout=0"))[
                "lock_timeout"
            ],
            "0",
        )
        # GUC names are case-insensitive: an upper-case pair is an override.
        self.assertEqual(
            option_settings(
                with_session_timeout_defaults("-c STATEMENT_TIMEOUT=30000")
            )["statement_timeout"],
            "30000",
        )


class DatabaseTimeoutMappingTests(SimpleTestCase):
    @staticmethod
    def _wrapped(error):
        exc = OperationalError("database error")
        exc.__cause__ = error
        return exc

    def test_query_canceled_maps_to_503_with_retry_after(self):
        from psycopg.errors import QueryCanceled

        response = database_timeout_response(
            self._wrapped(QueryCanceled("canceling statement due to statement timeout"))
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "2")
        body = json.loads(response.content)
        self.assertEqual(body["code"], "unavailable")
        self.assertEqual(body["details"], {"sqlstate": "57014"})

    def test_lock_not_available_maps_to_409_with_retry_after(self):
        from psycopg.errors import LockNotAvailable

        response = database_timeout_response(
            self._wrapped(LockNotAvailable("canceling statement due to lock timeout"))
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response["Retry-After"], "1")
        body = json.loads(response.content)
        self.assertEqual(body["code"], "conflict")
        self.assertEqual(body["details"], {"sqlstate": "55P03"})

    def test_lock_not_available_on_a_money_path_is_a_retryable_503(self):
        from psycopg.errors import LockNotAvailable

        response = database_timeout_response(
            self._wrapped(LockNotAvailable("canceling statement due to lock timeout")),
            retryable=True,
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "2")
        body = json.loads(response.content)
        self.assertEqual(body["code"], "unavailable")
        self.assertEqual(body["details"], {"sqlstate": "55P03"})

    def test_middleware_wires_money_lock_timeouts_to_a_retryable_503(self):
        # The wiring, not just the mapper: retryable=is_money_request(...)
        # must reach database_timeout_response from the middleware.
        from psycopg.errors import LockNotAvailable

        middleware = DatabaseTimeoutMiddleware(lambda request: None)
        factory = RequestFactory()
        error = self._wrapped(
            LockNotAvailable("canceling statement due to lock timeout")
        )
        money = middleware.process_exception(
            factory.post("/api/v1/store/orders/payment/verify/"), error
        )
        self.assertEqual(money.status_code, 503)
        self.assertEqual(money["Retry-After"], "2")
        other = middleware.process_exception(
            factory.post("/api/v1/store/products/"), error
        )
        self.assertEqual(other.status_code, 409)
        self.assertEqual(other["Retry-After"], "1")

    def test_other_database_errors_are_left_alone(self):
        from psycopg.errors import UniqueViolation

        self.assertIsNone(
            database_timeout_response(self._wrapped(UniqueViolation("duplicate")))
        )
        self.assertIsNone(database_timeout_response(OperationalError("down")))


class MoneyTaskBudgetPinTests(SimpleTestCase):
    def test_order_money_tasks_are_wrapped_with_the_money_budget(self):
        from orders import tasks

        for name in (
            "drain_recorded_captures",
            "drain_recorded_refunds",
            "issue_held_capture_refund",
            "reconcile_held_capture_refunds",
            "heal_stranded_captures",
            "sweep_refund_reservations",
        ):
            with self.subTest(task=name):
                wrapped = getattr(getattr(tasks, name).run, "__wrapped__", None)
                self.assertIsNotNone(wrapped)
                self.assertEqual(wrapped.__name__, name)


class DatabaseTimeoutMiddlewareLiveTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("Postgres session timeouts do not exist on this engine")
        self.factory = RequestFactory()

    def session_timeouts(self):
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            statement = _to_ms(cursor.fetchone()[0])
            cursor.execute("SHOW lock_timeout")
            lock = _to_ms(cursor.fetchone()[0])
        return statement, lock

    def test_slow_catalogue_statement_is_a_503_envelope_not_a_500(self):
        def slow_view(request):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(3)")
            return HttpResponse("unreachable")

        response = DatabaseTimeoutMiddleware(slow_view)(
            self.factory.get("/api/v1/store/products/")
        )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "2")
        body = json.loads(response.content)
        self.assertEqual(body["code"], "unavailable")
        self.assertEqual(body["details"], {"sqlstate": "57014"})
        # The finally block restored the session defaults.
        self.assertEqual(self.session_timeouts(), (5000, 1000))

    def test_slow_statement_through_the_full_stack_is_503(self):
        with self.settings(ROOT_URLCONF="tests.test_db_timeouts"):
            response = self.client.get("/api/v1/store/products/")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "2")
        self.assertEqual(json.loads(response.content)["code"], "unavailable")

    def test_money_path_keeps_a_larger_budget_than_catalogue(self):
        observed = {}

        def show_view(request):
            observed["timeouts"] = self.session_timeouts()
            return HttpResponse("ok")

        middleware = DatabaseTimeoutMiddleware(show_view)
        cases = (
            ("/api/v1/store/products/", (1500, 250)),
            ("/api/v1/store/cart/", (3000, 1000)),
            ("/api/v1/account/login/", (3000, 1000)),
            ("/api/v1/store/orders/checkout/", (15000, 3000)),
            ("/api/v1/webhooks/razorpay/", (15000, 3000)),
        )
        for url, expected in cases:
            with self.subTest(path=url):
                response = middleware(self.factory.get(url))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(observed["timeouts"], expected)
                self.assertEqual(self.session_timeouts(), (5000, 1000))

    def test_money_task_budget_is_15s_3s_and_restored(self):
        from common.db_timeouts import money_path_budget

        seen = {}

        @money_path_budget
        def task():
            seen["inside"] = self.session_timeouts()

        task()
        self.assertEqual(seen["inside"], (15000, 3000))
        self.assertEqual(self.session_timeouts(), (5000, 1000))

    def test_dead_pooled_connection_is_replaced_and_the_request_served(self):
        import psycopg

        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            dead_pid = cursor.fetchone()[0]
        with psycopg.connect(**connection.get_connection_params()) as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", [dead_pid])
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                rows = admin.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE pid = %s",
                    [dead_pid],
                ).fetchone()[0]
                if rows == 0:
                    break

        response = DatabaseTimeoutMiddleware(lambda request: HttpResponse("ok"))(
            self.factory.get("/api/v1/store/products/")
        )

        self.assertEqual(response.status_code, 200)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            self.assertNotEqual(cursor.fetchone()[0], dead_pid)

    def test_global_default_cancels_a_six_second_statement(self):
        # The documented global 5000 ms default, with no path tightening:
        # the statement is canceled by Postgres, not by a Python watchdog.
        with self.assertRaises(OperationalError) as caught:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(6)")
        self.assertEqual(sqlstate_of(caught.exception), "57014")

    def test_unclassified_path_issues_no_timeout_queries(self):
        with CaptureQueriesContext(connection) as captured:
            response = DatabaseTimeoutMiddleware(lambda request: HttpResponse("ok"))(
                self.factory.get("/health/")
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured.captured_queries, [])
