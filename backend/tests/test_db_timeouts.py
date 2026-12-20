"""Pins for the Postgres session timeout policy (backpressure slice 1)."""

import json
import re
import time
from unittest import mock

from django.db import OperationalError, connection
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import path

from common import middleware as common_middleware
from common.db_timeouts import (
    database_timeout_response,
    option_settings,
    sqlstate_of,
    timeouts_for_request,
    with_session_timeout_defaults,
)
from common.middleware import DatabaseTimeoutMiddleware, log_safe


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

    def test_log_safe_escapes_line_breaks(self):
        self.assertEqual(log_safe("/api/v1/store/products/"), "/api/v1/store/products/")
        self.assertEqual(log_safe("a\r\nb\tc"), r"a\x0d\x0ab\x09c")
        self.assertNotIn("\r", log_safe("a\r\nb"))
        self.assertNotIn("\n", log_safe("a\r\nb"))

    def test_legacy_api_aliases_fall_through_to_session_defaults(self):
        # The legacy-to-v1 mapping is gone: no /api/ alias is classified any
        # more (the kept restock alias included), so the session defaults win.
        for legacy_path, method in (
            ("/api/products/", "GET"),
            ("/api/cart/", "GET"),
            ("/api/accounts/login/", "POST"),
            ("/api/orders/checkout/", "POST"),
            ("/api/products/restock-unsubscribe/", "GET"),
        ):
            with self.subTest(path=legacy_path):
                self.assertIsNone(timeouts_for_request(legacy_path, method))
        # The v1 targets keep exactly the classes the old mapping pointed at.
        self.assertEqual(
            timeouts_for_request("/api/v1/store/products/", "GET"), (1500, 250)
        )
        self.assertEqual(
            timeouts_for_request("/api/v1/store/cart/", "GET"), (3000, 1000)
        )
        self.assertEqual(
            timeouts_for_request("/api/v1/account/login/", "POST"), (3000, 1000)
        )
        self.assertEqual(
            timeouts_for_request("/api/v1/store/orders/checkout/", "POST"),
            (15000, 3000),
        )

    def test_global_defaults_are_the_documented_values(self):
        self.assertEqual(
            option_settings(with_session_timeout_defaults(None)),
            {
                "statement_timeout": "5000",
                "lock_timeout": "1000",
                "idle_in_transaction_session_timeout": "60000",
            },
        )

    def test_both_libpq_option_spellings_are_parsed(self):
        # libpq accepts "-c name=value" and the fused "-cname=value"; both are
        # valid in a DATABASE_URL options string.
        self.assertEqual(
            option_settings("-c statement_timeout=30000"),
            {"statement_timeout": "30000"},
        )
        self.assertEqual(
            option_settings("-cstatement_timeout=30000"),
            {"statement_timeout": "30000"},
        )
        self.assertEqual(
            option_settings("-cstatement_timeout=30000 -c lock_timeout=250"),
            {"statement_timeout": "30000", "lock_timeout": "250"},
        )
        # Mixed spellings, and GUC names stay case-insensitive.
        self.assertEqual(
            option_settings("-cLOCK_TIMEOUT=250 -cstatement_timeout=30000"),
            {"lock_timeout": "250", "statement_timeout": "30000"},
        )
        self.assertEqual(
            option_settings("-c application_name=cartwright"),
            {"application_name": "cartwright"},
        )

    def test_a_fused_url_pair_keeps_its_value_over_the_default(self):
        merged = with_session_timeout_defaults("-cstatement_timeout=30000")
        self.assertEqual(option_settings(merged)["statement_timeout"], "30000")
        # Only the unset names get a default appended.
        self.assertEqual(option_settings(merged)["lock_timeout"], "1000")

    def test_url_pairs_win_over_pgoptions_which_win_over_defaults(self):
        from common.db_timeouts import merge_session_options

        merged = merge_session_options(
            "-c statement_timeout=30000",
            "-c statement_timeout=0 -c lock_timeout=0",
        )
        parsed = option_settings(merged)
        # An explicit DATABASE_URL pair is the deployment's setting...
        self.assertEqual(parsed["statement_timeout"], "30000")
        # ...PGOPTIONS still lifts a cap the URL did not name...
        self.assertEqual(parsed["lock_timeout"], "0")
        # ...and the untouched names keep the global defaults.
        self.assertEqual(parsed["idle_in_transaction_session_timeout"], "60000")

    def test_an_escaped_space_in_pgoptions_is_one_value(self):
        from common.db_timeouts import merge_session_options

        merged = merge_session_options(
            "-c application_name=cartwright",
            r"-c application_name=Cartwright\ Worker -c lock_timeout=0",
        )
        # The pinned pair is removed whole, never just its first word.
        self.assertNotIn("Worker", merged)
        self.assertEqual(option_settings(merged)["application_name"], "cartwright")
        self.assertEqual(option_settings(merged)["lock_timeout"], "0")

    def test_a_quoted_pgoptions_value_is_not_cut(self):
        from common.db_timeouts import merge_session_options

        merged = merge_session_options(
            "-c application_name=cartwright",
            '-c application_name="Cartwright Worker" -c lock_timeout=0',
        )
        self.assertNotIn("Worker", merged)
        self.assertEqual(option_settings(merged)["lock_timeout"], "0")

    def test_an_apostrophe_in_a_value_is_data_not_a_quote(self):
        from common.db_timeouts import merge_session_options

        # The server groups only backslash escapes; an apostrophe inside a
        # value must not swallow the options that follow it.
        parsed = option_settings(
            merge_session_options(
                "-c application_name=O'Reilly -c statement_timeout=0", ""
            )
        )
        self.assertEqual(parsed["application_name"], "O'Reilly")
        self.assertEqual(parsed["statement_timeout"], "0")

    def test_an_apostrophe_does_not_break_url_over_pgoptions(self):
        from common.db_timeouts import merge_session_options

        parsed = option_settings(
            merge_session_options(
                "-c application_name=O'Reilly -c lock_timeout=500",
                "-c lock_timeout=0",
            )
        )
        # The URL pair is the deployment's value even when its neighbour
        # carries an apostrophe; PGOPTIONS must not win by being appended.
        self.assertEqual(parsed.get("lock_timeout"), "500")
        self.assertEqual(parsed["application_name"], "O'Reilly")

    def test_escaped_pgoptions_values_survive_without_a_url_pin(self):
        from common.db_timeouts import merge_session_options

        merged = merge_session_options(
            None,
            r"-c application_name=Cartwright\ Worker -c search_path=public",
        )
        self.assertEqual(
            option_settings(merged)["application_name"], r"Cartwright\ Worker"
        )
        self.assertEqual(option_settings(merged)["search_path"], "public")

    def test_pgoptions_stays_last_for_the_release_migrate_lift(self):
        from common.db_timeouts import merge_session_options

        merged = merge_session_options(None, "-c statement_timeout=0")
        self.assertTrue(merged.endswith("-c statement_timeout=0"), merged)
        self.assertEqual(option_settings(merged)["statement_timeout"], "0")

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

    def test_dead_connection_retry_reapplies_the_same_class_budget(self):
        """A retry after a dead pooled connection must not drop the budget:
        PostgreSQL rejects ``'None'`` for statement_timeout, so the request
        would silently run with the session defaults."""
        calls = []

        def failing_then_ok(statement_ms, lock_ms):
            calls.append((statement_ms, lock_ms))
            if len(calls) == 1:
                raise OperationalError("server closed the connection unexpectedly")

        factory = RequestFactory()
        middleware = DatabaseTimeoutMiddleware(lambda request: HttpResponse("ok"))
        with (
            mock.patch.object(
                common_middleware, "set_session_timeouts", side_effect=failing_then_ok
            ),
            mock.patch.object(
                common_middleware, "connection", mock.Mock(vendor="postgresql")
            ),
            mock.patch.object(common_middleware, "reset_session_timeouts"),
        ):
            for url, expected in (
                ("/api/v1/store/products/", (1500, 250)),
                ("/api/v1/store/orders/checkout/", (15000, 3000)),
            ):
                with self.subTest(path=url):
                    calls.clear()
                    response = middleware(factory.get(url))
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(calls, [expected, expected])

    def test_other_database_errors_are_left_alone(self):
        from psycopg.errors import UniqueViolation

        self.assertIsNone(
            database_timeout_response(self._wrapped(UniqueViolation("duplicate")))
        )
        self.assertIsNone(database_timeout_response(OperationalError("down")))


class DatabaseTimeoutSetupFailureTests(SimpleTestCase):
    """A failed session-timeout SET: who may run without the path budget.

    Only a catalogue read can still answer from its cache (the breaker counts
    the outage), so only it is let through; a money path keeps the loud failure
    instead of running at the 5000/1000 session defaults. When nothing was
    applied there is nothing to RESET, so the finally must not reconnect to the
    connection just closed.
    """

    def setUp(self):
        self.factory = RequestFactory()
        self.view = mock.Mock(return_value=HttpResponse("ok"))
        self.middleware = DatabaseTimeoutMiddleware(self.view)

    def _run(self, request):
        with (
            mock.patch.object(
                common_middleware, "connection", mock.Mock(vendor="postgresql")
            ),
            mock.patch.object(
                common_middleware,
                "set_session_timeouts",
                side_effect=OperationalError("database is unreachable"),
            ),
            mock.patch.object(common_middleware, "reset_session_timeouts") as reset,
        ):
            response = self.middleware(request)
        return response, reset

    def test_a_catalogue_read_runs_when_the_budget_cannot_be_set(self):
        response, reset = self._run(self.factory.get("/api/v1/store/products/"))
        self.assertEqual(response.status_code, 200)
        self.view.assert_called_once()
        reset.assert_not_called()

    def test_a_money_path_keeps_the_setup_failure(self):
        with (
            mock.patch.object(
                common_middleware, "connection", mock.Mock(vendor="postgresql")
            ),
            mock.patch.object(
                common_middleware,
                "set_session_timeouts",
                side_effect=OperationalError("database is unreachable"),
            ),
            mock.patch.object(common_middleware, "reset_session_timeouts") as reset,
        ):
            with self.assertRaises(OperationalError):
                self.middleware(
                    self.factory.post("/api/v1/store/orders/payment/verify/")
                )
        self.view.assert_not_called()
        reset.assert_not_called()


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


class MoneyTaskRetryTests(TransactionTestCase):
    """A database timeout in a money task retries instead of dead-lettering.

    Every wrapped task is idempotent: each pass re-reads durable rows and the
    sale/refund writers apply each effect once, so a retry cannot
    double-process.
    """

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("the retry pin runs the session-budget wrapper")

    def _timeout(self):
        return OperationalError("canceling statement due to statement timeout")

    def _assert_retried_once(self, task, target, error, args=()):
        from orders import tasks as orders_tasks

        calls = []

        def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise error

        with mock.patch.object(orders_tasks, target, flaky):
            result = task.apply(args=args)
        self.assertEqual(len(calls), 2, f"{task.name}: {calls}")
        self.assertEqual(result.state, "SUCCESS", f"{task.name}: {result!r}")

    def test_a_statement_timeout_in_a_money_task_is_retried(self):
        from orders import tasks

        for name in (
            "drain_recorded_captures",
            "drain_recorded_refunds",
            "reconcile_held_capture_refunds",
            "heal_stranded_captures",
            "sweep_refund_reservations",
        ):
            with self.subTest(task=name):
                self._assert_retried_once(
                    getattr(tasks, name), "call_command", self._timeout()
                )
        self._assert_retried_once(
            tasks.issue_held_capture_refund,
            "execute_held_capture_refund",
            self._timeout(),
            args=(1, "pay_1"),
        )

    def test_the_sweep_task_unwraps_its_command_error_before_retrying(self):
        from django.core.management import CommandError

        from orders import tasks

        calls = []

        def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                try:
                    raise self._timeout()
                except OperationalError as exc:
                    raise CommandError("refund reservation sweep failed") from exc

        with mock.patch.object(tasks, "call_command", flaky):
            result = tasks.sweep_refund_reservations.apply()
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(result.state, "SUCCESS")

    def test_a_persistent_timeout_stops_at_the_retry_bound(self):
        from orders import tasks

        with mock.patch.object(
            tasks, "call_command", side_effect=self._timeout()
        ) as command:
            result = tasks.drain_recorded_captures.apply()
        # The task runs once and retries three times, then fails.
        self.assertEqual(command.call_count, 4)
        self.assertEqual(result.state, "FAILURE")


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

    def test_legacy_alias_keeps_the_session_defaults(self):
        # The legacy-to-v1 remap is gone from the middleware itself, not just
        # from the classifier table: a legacy alias reaches the view with the
        # session defaults still in force, while its v1 twin keeps its class.
        observed = {}

        def show_view(request):
            observed["timeouts"] = self.session_timeouts()
            return HttpResponse("ok")

        middleware = DatabaseTimeoutMiddleware(show_view)
        cases = (
            ("/api/products/", (5000, 1000)),
            ("/api/orders/checkout/", (5000, 1000)),
            ("/api/products/restock-unsubscribe/", (5000, 1000)),
            ("/api/v1/store/products/", (1500, 250)),
            ("/api/v1/store/orders/checkout/", (15000, 3000)),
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

    def test_merged_options_with_an_escaped_pgoptions_value_still_connect(self):
        import psycopg

        from common.db_timeouts import merge_session_options

        merged = merge_session_options(
            "-c application_name=cartwright",
            r"-c application_name=Cartwright\ Worker",
        )
        params = connection.get_connection_params()
        params["options"] = merged
        with psycopg.connect(**params) as other:
            shown = other.execute("SHOW application_name").fetchone()[0]
        self.assertEqual(shown, "cartwright")

    def test_an_escaped_pgoptions_value_reaches_the_server_intact(self):
        import psycopg

        from common.db_timeouts import merge_session_options

        merged = merge_session_options(None, r"-c application_name=Cartwright\ Worker")
        params = connection.get_connection_params()
        params["options"] = merged
        with psycopg.connect(**params) as other:
            shown = other.execute("SHOW application_name").fetchone()[0]
        self.assertEqual(shown, "Cartwright Worker")

    def test_an_apostrophe_value_keeps_the_explicit_timeout(self):
        import psycopg

        from common.db_timeouts import merge_session_options

        merged = merge_session_options(
            "-c application_name=O'Reilly -c statement_timeout=0", ""
        )
        params = connection.get_connection_params()
        params["options"] = merged
        with psycopg.connect(**params) as other:
            name = other.execute("SHOW application_name").fetchone()[0]
            statement = other.execute("SHOW statement_timeout").fetchone()[0]
        self.assertEqual(name, "O'Reilly")
        # The default must not be appended over the explicit zero.
        self.assertEqual(statement, "0")

    def test_an_apostrophe_value_keeps_url_over_pgoptions(self):
        import psycopg

        from common.db_timeouts import merge_session_options

        merged = merge_session_options(
            "-c application_name=O'Reilly -c lock_timeout=500",
            "-c lock_timeout=0",
        )
        params = connection.get_connection_params()
        params["options"] = merged
        with psycopg.connect(**params) as other:
            lock = other.execute("SHOW lock_timeout").fetchone()[0]
        self.assertEqual(lock, "500ms")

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

        observed = {}

        def show_view(request):
            observed["timeouts"] = self.session_timeouts()
            return HttpResponse("ok")

        response = DatabaseTimeoutMiddleware(show_view)(
            self.factory.get("/api/v1/store/products/")
        )

        self.assertEqual(response.status_code, 200)
        # The retry after the dead connection reapplied the catalogue budget.
        self.assertEqual(observed["timeouts"], (1500, 250))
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
