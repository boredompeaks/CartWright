"""Catalogue read degradation: versioned cache, breaker and goodput counters."""

import contextlib
import random
import threading
import time
import unittest
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from django.db import OperationalError, connection, transaction
from django.db.models.signals import post_delete, post_save
from django.http import QueryDict
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext

from common import breaker as common_breaker
from common import middleware as common_middleware
from common.breaker import CircuitBreaker
from common.testing import ApiTestCase
from products import catalogue
from products import views as product_views
from products.models import Product, ProductVariant

URL = "/api/v1/store/products/"


def _db_timeout():
    return OperationalError("canceling statement due to statement timeout")


class CatalogueDegradationTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        for index in range(3):
            self.make_product(name=f"Rose {index}", price="10.00")
        catalogue.reset_catalogue_state()

    def tearDown(self):
        catalogue.reset_catalogue_state()
        super().tearDown()

    def _queries(self, params=None):
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(URL, params or {})
        return captured, response

    def _open_breaker(self, *, serves_stale):
        """Five DB failures on an entry older than the fresh window (if any);
        each answers 200 from the stale entry or 503."""
        with mock.patch.object(catalogue, "_now", return_value=time.time() + 11):
            with mock.patch.object(
                product_views, "_catalogue_payload", side_effect=_db_timeout()
            ):
                for _ in range(5):
                    response = self.client.get(URL)
                    self.assertEqual(response.status_code, 200 if serves_stale else 503)
        self.assertEqual(catalogue.breaker.state(), "open")

    # -- cache ---------------------------------------------------------

    def test_second_identical_get_runs_no_queries(self):
        first = self.client.get(URL)
        self.assertEqual(first.status_code, 200)
        captured, second = self._queries()
        self.assertEqual(second.status_code, 200)
        self.assertEqual(captured.captured_queries, [])
        self.assertEqual(second.json(), first.json())
        self.assertNotIn(catalogue.DEGRADED_HEADER, second)

    def test_entry_is_rebuilt_after_the_fresh_window(self):
        self.client.get(URL)
        with mock.patch.object(catalogue, "_now", return_value=time.time() + 11):
            captured, response = self._queries()
        self.assertEqual(response.status_code, 200)
        self.assertGreater(len(captured.captured_queries), 0)

    def test_staff_get_bypasses_the_cache(self):
        self.client.force_authenticate(self.make_staff())
        key = catalogue._page_key("", "1")
        first = self.client.get(URL)
        self.assertEqual(first.status_code, 200)
        self.assertIsNone(cache.get(key))
        captured, second = self._queries()
        self.assertEqual(second.status_code, 200)
        self.assertGreater(len(captured.captured_queries), 0)
        self.assertIsNone(cache.get(key))

    def test_variant_write_bumps_the_version_and_invalidates(self):
        self.client.get(URL)
        version = catalogue.catalogue_version()
        with self.captureOnCommitCallbacks(execute=True):
            self.make_variant(product=Product.objects.first(), name="New Size")
        self.assertNotEqual(catalogue.catalogue_version(), version)
        captured, response = self._queries()
        self.assertEqual(response.status_code, 200)
        self.assertGreater(len(captured.captured_queries), 0)

    def test_product_write_bumps_the_version(self):
        version = catalogue.catalogue_version()
        with self.captureOnCommitCallbacks(execute=True):
            self.make_product(name="Fresh Rose", price="11.00")
        self.assertNotEqual(catalogue.catalogue_version(), version)

    def test_invalidation_waits_for_commit(self):
        version = catalogue.catalogue_version()
        with self.captureOnCommitCallbacks() as callbacks:
            self.make_product(name="Deferred Rose")
        self.assertEqual(catalogue.catalogue_version(), version)
        self.assertTrue(callbacks)
        callbacks[-1]()
        self.assertNotEqual(catalogue.catalogue_version(), version)

    def test_invalidation_receivers_are_scoped_to_catalogue_models(self):
        """Only Product/ProductVariant writes may bump: a global receiver
        would invalidate on every model write and defeat the cache."""

        def receiver_names(signal, sender):
            sync, asynchronous = signal._live_receivers(sender)
            return {
                f"{receiver.__module__}.{receiver.__qualname__}"
                for receiver in list(sync) + list(asynchronous)
            }

        name = "products.catalogue._bump_version"
        for signal in (post_save, post_delete):
            for sender in (Product, ProductVariant):
                with self.subTest(signal=signal, sender=sender):
                    self.assertIn(name, receiver_names(signal, sender))
            self.assertNotIn(name, receiver_names(signal, User))

    def test_unrelated_model_writes_do_not_bump_the_version(self):
        version = catalogue.catalogue_version()
        with self.captureOnCommitCallbacks(execute=True):
            self.make_user(username="unrelated")
        self.assertEqual(catalogue.catalogue_version(), version)

    def test_a_cache_error_never_aborts_a_write(self):
        version = catalogue.catalogue_version()
        with mock.patch.object(
            catalogue.cache, "set", side_effect=RuntimeError("redis down")
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.make_product(name="Resilient Rose")
        self.assertTrue(Product.objects.filter(name="Resilient Rose").exists())
        self.assertEqual(catalogue.catalogue_version(), version)

    # -- breaker -------------------------------------------------------

    def test_breaker_opens_on_the_fifth_dependency_failure(self):
        with mock.patch.object(
            product_views, "_catalogue_payload", side_effect=_db_timeout()
        ):
            for _ in range(4):
                self.assertEqual(self.client.get(URL).status_code, 503)
                self.assertEqual(catalogue.breaker.state(), "closed")
            self.assertEqual(self.client.get(URL).status_code, 503)
        self.assertEqual(catalogue.breaker.state(), "open")

    def test_failure_window_is_bounded(self):
        for count in range(1, 5):
            catalogue.breaker.record_failure()
            self.assertEqual(catalogue.breaker.state(), "closed")
            self.assertEqual(catalogue.breaker.failure_count(), count)
        catalogue.breaker.record_failure()
        self.assertEqual(catalogue.breaker.state(), "open")
        self.assertEqual(catalogue.breaker.failure_count(), 0)

    def test_half_open_allows_exactly_one_probe(self):
        for _ in range(5):
            catalogue.breaker.record_failure()
        with mock.patch.object(
            catalogue.breaker, "_clock", return_value=time.time() + 31
        ):
            self.assertEqual(catalogue.breaker.state(), "half-open")
            self.assertTrue(catalogue.breaker.allow())
            self.assertFalse(catalogue.breaker.allow())

    def test_concurrent_callers_claim_exactly_one_probe(self):
        for _ in range(5):
            catalogue.breaker.record_failure()
        claims = []
        barrier = threading.Barrier(8)

        def claim():
            barrier.wait()
            claims.append(catalogue.breaker.allow())

        with mock.patch.object(
            catalogue.breaker, "_clock", return_value=time.time() + 31
        ):
            threads = [threading.Thread(target=claim) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(claims.count(True), 1)
        self.assertEqual(claims.count(False), 7)

    def test_breaker_invariants_over_random_sequences(self):
        rng = random.Random(20261219)
        now = [time.time()]
        with mock.patch.object(catalogue.breaker, "_clock", side_effect=lambda: now[0]):
            for _ in range(300):
                now[0] += rng.choice([0, 0.5, 5, 30])
                action = rng.choice(["fail", "success", "allow"])
                if action == "fail":
                    catalogue.breaker.record_failure()
                elif action == "success":
                    catalogue.breaker.record_success()
                else:
                    catalogue.breaker.allow()
                state = catalogue.breaker.state()
                self.assertIn(state, ("closed", "open", "half-open"))
                # The window never exceeds the threshold, and an open breaker
                # never admits.
                self.assertLessEqual(
                    catalogue.breaker.failure_count(),
                    catalogue.breaker.threshold,
                )
                if state == "open":
                    self.assertFalse(catalogue.breaker.allow())

    def test_probe_is_released_when_the_build_raises(self):
        self._open_breaker(serves_stale=False)
        with mock.patch.object(
            catalogue.breaker, "_clock", return_value=time.time() + 31
        ):
            with mock.patch.object(
                product_views, "_catalogue_payload", side_effect=ValueError("bug")
            ):
                with self.assertRaises(ValueError):
                    self.client.get(URL)
            self.assertEqual(catalogue.breaker.state(), "open")
            self.assertFalse(catalogue.breaker.probe_pending())

    def test_a_code_error_does_not_trip_the_breaker(self):
        with mock.patch.object(
            product_views, "_catalogue_payload", side_effect=ValueError("bug")
        ):
            for _ in range(5):
                with self.assertRaises(ValueError):
                    self.client.get(URL)
        self.assertEqual(catalogue.breaker.state(), "closed")
        self.assertEqual(catalogue.breaker.failure_count(), 0)

    def test_a_build_slower_than_its_budget_is_a_failure(self):
        for param, gate, other in (
            ("category", catalogue.breaker, catalogue.search_breaker),
            ("search", catalogue.search_breaker, catalogue.breaker),
        ):
            with self.subTest(param=param):
                catalogue.reset_catalogue_state()
                with mock.patch.object(catalogue, "_deadline_ms", return_value=0):
                    for index in range(5):
                        response = self.client.get(URL, {param: f"rose-{index}"})
                        self.assertEqual(response.status_code, 200)
                self.assertEqual(gate.state(), "open")
                self.assertEqual(other.state(), "closed")

    def test_breaker_defaults_and_closed_state(self):
        bare = CircuitBreaker("bare")
        self.assertEqual((bare.threshold, bare.window, bare.open_for), (5, 30.0, 30.0))
        self.assertIs(bare._clock, time.time)
        self.assertEqual(bare.state(), "closed")
        self.assertTrue(bare.allow())

    def test_state_at_the_open_boundary_is_half_open(self):
        for _ in range(5):
            catalogue.breaker.record_failure()
        open_until = cache.get(catalogue.breaker._open_key)
        with mock.patch.object(catalogue.breaker, "_clock", return_value=open_until):
            self.assertEqual(catalogue.breaker.state(), "half-open")

    def test_a_late_failure_while_open_does_not_extend_the_window(self):
        for _ in range(5):
            catalogue.breaker.record_failure()
        open_until = cache.get(catalogue.breaker._open_key)
        catalogue.breaker.record_failure()
        self.assertEqual(cache.get(catalogue.breaker._open_key), open_until)
        self.assertEqual(catalogue.breaker.failure_count(), 0)

    def test_plain_success_keeps_the_failure_window(self):
        catalogue.breaker.record_failure()
        catalogue.breaker.record_failure()
        catalogue.breaker.record_success()
        self.assertEqual(catalogue.breaker.failure_count(), 2)

    def test_probe_success_closes_the_breaker(self):
        for _ in range(5):
            catalogue.breaker.record_failure()
        with mock.patch.object(
            catalogue.breaker, "_clock", return_value=time.time() + 31
        ):
            self.assertTrue(catalogue.breaker.allow())
            self.assertTrue(catalogue.breaker.probe_pending())
            catalogue.breaker.record_success()
        self.assertEqual(catalogue.breaker.state(), "closed")
        self.assertEqual(catalogue.breaker.failure_count(), 0)

    def test_released_probe_leaves_the_breaker_half_open(self):
        for _ in range(5):
            catalogue.breaker.record_failure()
        open_until = cache.get(catalogue.breaker._open_key)
        with mock.patch.object(
            catalogue.breaker, "_clock", return_value=time.time() + 31
        ):
            self.assertTrue(catalogue.breaker.allow())
            catalogue.breaker.release_probe()
            self.assertFalse(catalogue.breaker.probe_pending())
            self.assertEqual(catalogue.breaker.state(), "half-open")
            self.assertEqual(cache.get(catalogue.breaker._open_key), open_until)
            # The next request may probe instead of inheriting a closed breaker.
            self.assertTrue(catalogue.breaker.allow())

    def test_a_rejected_filter_does_not_close_a_half_open_breaker(self):
        """A 400 is not evidence the dependency recovered."""
        self._open_breaker(serves_stale=False)
        with mock.patch.object(
            catalogue.breaker, "_clock", return_value=time.time() + 31
        ):
            response = self.client.get(URL, {"min_price": "abc"})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(catalogue.breaker.state(), "half-open")
            self.assertFalse(catalogue.breaker.probe_pending())

    def test_deadline_follows_the_request_class(self):
        cases = (
            (QueryDict("search=rose"), settings.CATALOGUE_SEARCH_DEADLINE_MS),
            (QueryDict("facets=1"), settings.CATALOGUE_FACETS_DEADLINE_MS),
            (QueryDict(""), settings.CATALOGUE_LIST_DEADLINE_MS),
        )
        for query, expected in cases:
            with self.subTest(query=query):
                request = mock.Mock(query_params=query)
                self.assertEqual(catalogue._deadline_ms(request), expected)

    def test_deleting_a_product_bumps_the_version(self):
        product = Product.objects.first()
        variant = product.variants.first()
        version = catalogue.catalogue_version()
        with self.captureOnCommitCallbacks(execute=True):
            variant.delete()
        self.assertNotEqual(catalogue.catalogue_version(), version)
        version = catalogue.catalogue_version()
        with self.captureOnCommitCallbacks(execute=True):
            product.delete()
        self.assertNotEqual(catalogue.catalogue_version(), version)

    # -- degradation ---------------------------------------------------

    def test_open_breaker_without_an_entry_sheds_with_retry_after(self):
        self._open_breaker(serves_stale=False)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "5")
        self.assertEqual(response.json()["code"], "unavailable")
        # Five sheds while the breaker was tripping, then this one.
        self.assertEqual(catalogue.catalogue_snapshot()["shed"], 6)

    def test_open_breaker_serves_stale_entry_with_degraded_header(self):
        first = self.client.get(URL)
        with mock.patch.object(catalogue, "_now", return_value=time.time() + 11):
            self._open_breaker(serves_stale=True)
            captured, degraded = self._queries()
        self.assertEqual(degraded.status_code, 200)
        self.assertEqual(degraded[catalogue.DEGRADED_HEADER], "catalogue")
        self.assertEqual(captured.captured_queries, [])
        self.assertEqual(degraded.json(), first.json())

    def test_entry_past_the_stale_window_is_shed(self):
        self.client.get(URL)
        self._open_breaker(serves_stale=True)
        with mock.patch.object(catalogue, "_now", return_value=time.time() + 61):
            response = self.client.get(URL)
        self.assertEqual(response.status_code, 503)

    def test_page_entry_ttl_is_the_stale_window(self):
        """The cache timeout is the stale window, not the fresh one.

        The stale-window tests above mock ``_now``, which cannot see a real
        cache expiry; only waiting can discriminate the TTL (PR377-F2).
        """
        with self.settings(CATALOGUE_CACHE_SECONDS=0, CATALOGUE_STALE_SECONDS=5):
            first = self.client.get(URL)
            self.assertEqual(first.status_code, 200)
            for _ in range(5):
                catalogue.breaker.record_failure()
            self.assertEqual(catalogue.breaker.state(), "open")
            time.sleep(1.1)
            response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response[catalogue.DEGRADED_HEADER], "catalogue")
        self.assertEqual(response.json(), first.json())

    def test_open_catalogue_breaker_leaves_health_alone(self):
        self._open_breaker(serves_stale=False)
        self.assertEqual(self.client.get("/health/").status_code, 200)

    def test_probe_ttl_is_bounded_by_open_for(self):
        for _ in range(5):
            catalogue.breaker.record_failure()
        with mock.patch.object(
            catalogue.breaker, "_clock", return_value=time.time() + 31
        ):
            with mock.patch.object(cache, "add", wraps=cache.add) as add:
                self.assertTrue(catalogue.breaker.allow())
        self.assertEqual(add.call_args.kwargs["timeout"], catalogue.breaker.open_for)

    def test_open_breaker_shed_envelope_has_empty_details(self):
        self._open_breaker(serves_stale=False)
        self.assertEqual(
            self.client.get(URL).json(),
            {
                "error": "The catalogue is busy. Retry shortly.",
                "code": "unavailable",
                "details": {},
            },
        )

    def _database_down(self):
        """The middleware's session-timeout SQL and the view's build both fail
        like a stopped PostgreSQL; the connection object is isolated so the
        real one is never closed."""
        stack = contextlib.ExitStack()
        stack.enter_context(
            mock.patch.object(
                common_middleware, "connection", mock.Mock(vendor="postgresql")
            )
        )
        stack.enter_context(
            mock.patch.object(
                common_middleware, "set_session_timeouts", side_effect=_db_timeout()
            )
        )
        stack.enter_context(
            mock.patch.object(common_middleware, "reset_session_timeouts")
        )
        stack.enter_context(
            mock.patch.object(
                product_views, "_catalogue_payload", side_effect=_db_timeout()
            )
        )
        return stack

    def test_database_outage_with_fresh_cache_answers_200(self):
        first = self.client.get(URL)
        with self._database_down():
            response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), first.json())

    def test_database_outage_with_stale_cache_answers_degraded(self):
        self.client.get(URL)
        with mock.patch.object(catalogue, "_now", return_value=time.time() + 11):
            with self._database_down():
                response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response[catalogue.DEGRADED_HEADER], "catalogue")

    def test_database_outage_without_cache_answers_503(self):
        with self._database_down():
            response = self.client.get(URL)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "5")
        self.assertEqual(catalogue.breaker.failure_count(), 1)

    def test_health_reports_unknown_when_the_cache_is_down(self):
        down = mock.Mock()
        down.get.side_effect = RuntimeError("redis down")
        with mock.patch.object(common_breaker, "cache", down):
            public = self.client.get("/health/")
            self.client.force_authenticate(self.make_staff())
            staff = self.client.get("/api/v1/admin/health/")
        self.assertEqual(public.status_code, 200)
        self.assertEqual(staff.status_code, 200)
        self.assertEqual(staff.json()["checks"]["catalogue_breaker_state"], "unknown")

    def test_breaker_fails_open_when_the_cache_is_down(self):
        down = mock.Mock()
        down.get.side_effect = RuntimeError("redis down")
        with mock.patch.object(common_breaker, "cache", down):
            self.assertTrue(catalogue.breaker.allow())
            catalogue.breaker.record_failure()

    # -- goodput signal -------------------------------------------------

    def test_cache_keeps_goodput_at_a_fixed_offered_load(self):
        first = self.client.get(URL)
        self.assertEqual(first.status_code, 200)
        responses = []
        with CaptureQueriesContext(connection) as queries:
            for _ in range(19):
                responses.append(self.client.get(URL))
        self.assertEqual([response.status_code for response in responses], [200] * 19)
        self.assertEqual(queries.captured_queries, [])
        snapshot = catalogue.catalogue_snapshot()
        self.assertEqual(snapshot["served"], 20)
        self.assertEqual(snapshot["shed"], 0)
        self.assertEqual(snapshot["cache_misses"], 1)
        self.assertEqual(snapshot["cache_hits"], 19)

    def test_counter_invariants_hold_over_mixed_traffic(self):
        self.client.get(URL)
        self.client.get(URL)
        self.client.get(URL, {"min_price": "abc"})
        self.client.get(URL, {"search": "rose"})
        self._open_breaker(serves_stale=True)
        for _ in range(3):
            self.client.get(URL)
        snapshot = catalogue.catalogue_snapshot()
        # 12 requests: every one is a cache lookup, the 400 filter is neither
        # served nor shed, the other 11 answered 200.
        self.assertEqual(snapshot["cache_hits"], 9)
        self.assertEqual(snapshot["cache_misses"], 3)
        self.assertEqual(snapshot["served"], 11)
        self.assertEqual(snapshot["shed"], 0)
        self.assertEqual(snapshot["breaker_state"], "open")

    def test_latency_ewma_moves_toward_the_sample(self):
        catalogue._observe_latency(100)
        self.assertEqual(catalogue.catalogue_snapshot()["latency_ms"], 100.0)
        catalogue._observe_latency(200)
        self.assertEqual(catalogue.catalogue_snapshot()["latency_ms"], 120.0)

    def test_staff_health_reports_the_catalogue_signal(self):
        self.client.get(URL)
        self.client.force_authenticate(self.make_staff())
        checks = self.client.get("/api/v1/admin/health/").json()["checks"]
        self.assertEqual(checks["catalogue_breaker_state"], "closed")
        self.assertIsInstance(checks["catalogue_latency_ms"], float)
        self.assertEqual(checks["catalogue_served"], 1)
        self.assertEqual(checks["catalogue_shed"], 0)
        self.assertEqual(checks["catalogue_cache_hits"], 0)
        self.assertEqual(checks["catalogue_cache_misses"], 1)
        self.assertEqual(checks["catalogue_degraded"], 0)


class _DeadCache(LocMemCache):
    """A real cache backend whose every operation raises like a Redis outage."""

    def _raise(self, *args, **kwargs):
        raise ConnectionError("Error connecting to redis: connection refused")

    get = _raise
    set = _raise
    add = _raise
    delete = _raise
    delete_many = _raise


class _PageCacheFailingCache(LocMemCache):
    """Only the catalogue page cache is down; the breaker's keys still work."""

    @staticmethod
    def _is_catalogue(key):
        return str(key).startswith("catalogue:")

    def get(self, key, *args, **kwargs):
        if self._is_catalogue(key):
            raise ConnectionError("Error connecting to redis on GET: refused")
        return super().get(key, *args, **kwargs)

    def set(self, key, *args, **kwargs):
        if self._is_catalogue(key):
            raise ConnectionError("Error connecting to redis on SET: refused")
        return super().set(key, *args, **kwargs)


class _PageWriteFailingCache(LocMemCache):
    """Reads work; only the post-build page write raises."""

    def set(self, key, *args, **kwargs):
        if str(key).startswith("catalogue:"):
            raise ConnectionError("Error connecting to redis on SET: refused")
        return super().set(key, *args, **kwargs)


def _caches(backend):
    return {
        "default": {
            "BACKEND": f"tests.test_catalogue_degradation.{backend}",
            "LOCATION": backend,
        },
        "alerts": settings.CACHES["alerts"],
    }


class ReadPathCacheOutageTests(ApiTestCase):
    """PR377-F1: cache I/O on the read path is a miss, never a 500, and it
    must not keep a database outage from reaching the breaker."""

    def setUp(self):
        super().setUp()
        self.make_product(name="Outage Rose", price="10.00")
        catalogue.reset_catalogue_state()

    def tearDown(self):
        catalogue.reset_catalogue_state()
        super().tearDown()

    def _get(self):
        return Client(raise_request_exception=False).get(URL)

    def test_get_is_answered_while_the_cache_is_dead(self):
        with override_settings(CACHES=_caches("_DeadCache")):
            response = self._get()
        self.assertEqual(response.status_code, 200)

    def test_database_failure_still_reaches_the_breaker_while_the_cache_is_dead(self):
        with override_settings(CACHES=_caches("_DeadCache")):
            with mock.patch.object(
                product_views, "_catalogue_payload", side_effect=_db_timeout()
            ) as build:
                response = self._get()
        self.assertTrue(build.called)
        self.assertEqual(response.status_code, 503)

    def test_database_failure_is_counted_while_the_page_cache_is_down(self):
        with override_settings(CACHES=_caches("_PageCacheFailingCache")):
            with mock.patch.object(
                product_views, "_catalogue_payload", side_effect=_db_timeout()
            ):
                response = self._get()
            self.assertEqual(catalogue.breaker.failure_count(), 1)
        self.assertEqual(response.status_code, 503)

    def test_get_is_answered_when_only_the_page_write_fails(self):
        with override_settings(CACHES=_caches("_PageWriteFailingCache")):
            response = self._get()
        self.assertEqual(response.status_code, 200)


def _canceled():
    error = OperationalError("canceling statement due to statement timeout")
    cause = Exception()
    cause.sqlstate = "57014"
    error.__cause__ = cause
    return error


class SearchBreakerIsolationTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.product = self.make_product(name="Rose", price="10.00")
        catalogue.reset_catalogue_state()

    def tearDown(self):
        catalogue.reset_catalogue_state()
        super().tearDown()

    def _fail(self, error, params, times=5):
        with mock.patch.object(product_views, "_catalogue_payload", side_effect=error):
            for attempt in range(times):
                response = self.client.get(URL, {**params, "page": attempt})
        return response

    def _assert_browsing_is_up(self):
        for url, params in (
            (URL, {}),
            (URL, {"category": self.product.category}),
            (f"{URL}{self.product.slug}/", {}),
        ):
            with self.subTest(url=url, params=params):
                self.assertEqual(self.client.get(url, params).status_code, 200)

    def _assert_search_is_shed(self):
        response = self.client.get(URL, {"search": "unseen"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Retry-After"], "5")

    @unittest.skipUnless(connection.vendor == "postgresql", "a real statement timeout")
    def test_searches_canceled_by_postgres_leave_browsing_up(self):
        build = product_views._catalogue_payload

        def slow_search(request):
            if request.query_params.get("search"):
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SET LOCAL statement_timeout = 20")
                    cursor.execute("SELECT pg_sleep(1)")
            return build(request)

        with mock.patch.object(
            product_views, "_catalogue_payload", side_effect=slow_search
        ):
            for attempt in range(5):
                response = self.client.get(URL, {"search": f"rose {attempt}"})
                self.assertEqual(response.status_code, 503)
            self._assert_search_is_shed()
            self._assert_browsing_is_up()
        self.assertEqual(catalogue.search_breaker.state(), "open")
        self.assertEqual(catalogue.breaker.failure_count(), 0)

    def test_searches_over_their_deadline_leave_browsing_up(self):
        with override_settings(CATALOGUE_SEARCH_DEADLINE_MS=-1):
            for attempt in range(5):
                self.client.get(URL, {"search": "rose", "page": attempt})
        self._assert_search_is_shed()
        self._assert_browsing_is_up()
        self.assertEqual(catalogue.breaker.failure_count(), 0)

    def test_an_outage_seen_by_searches_still_opens_the_main_breaker(self):
        self._fail(OperationalError("connection refused"), {"search": "rose"})
        self.assertEqual(catalogue.breaker.state(), "open")
        self.assertEqual(catalogue.search_breaker.state(), "open")

    def test_an_open_main_breaker_sheds_search_and_is_named(self):
        self._fail(_canceled(), {})
        with self.assertLogs(catalogue.logger, "WARNING") as logs:
            self._assert_search_is_shed()
        self.assertIn("breaker=catalogue breaker_state=open", logs.output[0])
        self.assertEqual(catalogue.search_breaker.state(), "closed")

    def test_staff_health_shows_an_open_search_breaker(self):
        with self.assertLogs(catalogue.logger, "WARNING") as logs:
            self._fail(_canceled(), {"search": "rose"}, times=6)
        self.assertIn("breaker=catalogue-search breaker_state=open", logs.output[-1])
        self.client.force_authenticate(self.make_staff())
        checks = self.client.get("/api/v1/admin/health/").json()["checks"]
        self.assertEqual(checks["catalogue_search_breaker_state"], "open")
        self.assertEqual(checks["catalogue_breaker_state"], "closed")

    def test_search_never_takes_the_main_probe(self):
        self._fail(_canceled(), {})
        later = time.time() + 31
        with mock.patch.object(catalogue.breaker, "_clock", return_value=later):
            self._assert_search_is_shed()
            self.assertFalse(catalogue.breaker.probe_pending())
            self.assertEqual(self.client.get(URL).status_code, 200)
            self.assertEqual(self.client.get(URL, {"search": "rose"}).status_code, 200)

    def test_a_good_probe_closes_the_search_breaker(self):
        self._fail(_canceled(), {"search": "rose"})
        later = time.time() + 31
        with mock.patch.object(catalogue.search_breaker, "_clock", return_value=later):
            response = self.client.get(URL, {"search": "rose", "page": 9})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(catalogue.search_breaker.state(), "closed")

    def test_an_unexpected_error_in_a_search_probe_reopens_only_search(self):
        self._fail(_canceled(), {"search": "rose"})
        later = time.time() + 31
        with (
            mock.patch.object(catalogue.search_breaker, "_clock", return_value=later),
            self.assertRaises(RuntimeError),
        ):
            self._fail(RuntimeError("boom"), {"search": "rose"}, times=1)
        self.assertFalse(catalogue.search_breaker.probe_pending())
        self.assertEqual(catalogue.breaker.failure_count(), 0)

    @override_settings(
        CATALOGUE_BREAKER_FAILURES=2,
        CATALOGUE_BREAKER_WINDOW_SECONDS=7,
        CATALOGUE_BREAKER_OPEN_SECONDS=9,
    )
    def test_a_catalogue_breaker_takes_the_configured_thresholds(self):
        built = catalogue._new_breaker("probe")
        self.assertEqual(
            (built.name, built.threshold, built.window, built.open_for),
            ("probe", 2, 7, 9),
        )
        self.assertEqual(catalogue.search_breaker.name, "catalogue-search")
