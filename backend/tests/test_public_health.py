"""The public probe: published checks only, measured at most once per window."""

import json
import threading
from unittest import mock

from django.db import OperationalError, connection
from django.test import SimpleTestCase, TransactionTestCase, tag
from django.test.client import RequestFactory
from django.test.utils import CaptureQueriesContext

from common import pressure
from common.probe_cache import (
    REFRESH_WAIT_SECONDS,
    STALE_LIMIT_SECONDS,
    WINDOW_SECONDS,
    ProbeCache,
)
from common.testing import ApiTestCase
from ops import services, views
from ops.health_probe import public_health


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@tag("ops")
class PublicHealthQueryTests(ApiTestCase):
    def probe(self, calls=1):
        with CaptureQueriesContext(connection) as captured:
            responses = [self.client.get("/health/") for _ in range(calls)]
        return responses, [query["sql"] for query in captured.captured_queries]

    def test_many_calls_in_one_window_cost_what_one_costs(self):
        _, first = self.probe()
        responses, later = self.probe(calls=20)

        self.assertTrue(first)
        self.assertEqual(later, [])
        self.assertEqual({response.status_code for response in responses}, {200})

    def test_no_staff_count_is_computed(self):
        _, queries = self.probe()

        self.assertFalse([sql for sql in queries if "products_product" in sql])

    def test_body_holds_exactly_the_published_fields(self):
        # Load is judged from the whole process, so earlier tests would leak in.
        with mock.patch.object(pressure, "current", return_value={"state": "busy"}):
            body = self.client.get("/health/").json()

        self.assertEqual(
            body,
            {
                "status": "ok",
                "checks": {
                    "database": True,
                    "media_writable": True,
                    "shipping_configured": False,
                    "notification_outbox_healthy": True,
                },
                "load": "busy",
            },
        )

    def test_outage_and_recovery_each_show_after_one_window(self):
        clock = Clock()
        down = mock.patch.object(
            services.Order.objects, "exists", side_effect=OperationalError("gone")
        )
        with mock.patch.object(public_health, "_clock", clock):
            self.assertEqual(self.client.get("/health/").status_code, 200)
            with down:
                clock.now += WINDOW_SECONDS - 1
                self.assertEqual(self.client.get("/health/").status_code, 200)
                clock.now += 1
                outage = self.client.get("/health/")
            self.assertEqual(outage.status_code, 503)
            self.assertFalse(outage.json()["checks"]["database"])
            self.assertEqual(self.client.get("/health/").status_code, 503)
            clock.now += WINDOW_SECONDS
            self.assertEqual(self.client.get("/health/").status_code, 200)


@tag("ops")
class PublicHealthConcurrencyTests(TransactionTestCase):
    def test_concurrent_probes_on_a_cold_process_measure_once(self):
        public_health.reset()
        self.addCleanup(public_health.reset)
        entered, release = threading.Event(), threading.Event()
        measured, statuses = [], []

        def slow_media_check():
            measured.append(1)
            entered.set()
            release.wait(10)
            return True

        def call():
            try:
                response = views.health(RequestFactory().get("/health/"))
                statuses.append(json.loads(response.content)["status"])
            finally:
                connection.close()

        with mock.patch.object(services, "_media_writable", slow_media_check):
            threads = [threading.Thread(target=call) for _ in range(8)]
            threads[0].start()
            self.assertTrue(entered.wait(5))
            for thread in threads[1:]:
                thread.start()
            # The followers give up waiting while the refresh is still stuck.
            for thread in threads[1:]:
                thread.join(REFRESH_WAIT_SECONDS + 3)
            self.assertEqual(statuses, ["degraded"] * 7)
            release.set()
            threads[0].join(10)

        self.assertEqual(len(measured), 1)
        self.assertEqual(statuses[-1], "ok")


@tag("ops")
class ProbeCacheTests(SimpleTestCase):
    def setUp(self):
        self.clock = Clock()
        self.outcomes = []
        self.calls = 0
        self.cache = ProbeCache(self.measure, lambda: "unconfirmed", self.clock)

    def measure(self):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        return outcome() if callable(outcome) else outcome

    def stuck_refresh(self, answer):
        """Start a refresh in another thread and leave it running."""
        entered, release = threading.Event(), threading.Event()

        def block():
            entered.set()
            release.wait(10)
            return answer

        self.outcomes.append(block)
        thread = threading.Thread(target=self.cache.get)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(5))
        return thread, release

    def test_answer_expires_after_the_window(self):
        self.outcomes = ["first", "second"]
        self.assertEqual(self.cache.get(), "first")
        self.clock.now += WINDOW_SECONDS - 0.1
        self.assertEqual(self.cache.get(), "first")
        self.clock.now += 0.1
        self.assertEqual(self.cache.get(), "second")

    def test_a_failing_measure_is_held_for_the_window_then_retried(self):
        def boom():
            raise RuntimeError("boom")

        self.outcomes = [boom, "ok"]
        with self.assertLogs("common.probe_cache", "ERROR"):
            self.assertEqual(self.cache.get(), "unconfirmed")
        self.assertEqual(self.cache.get(), "unconfirmed")
        self.assertEqual(self.calls, 1)
        self.clock.now += WINDOW_SECONDS
        self.assertEqual(self.cache.get(), "ok")

    def test_an_interrupted_refresh_does_not_block_later_ones(self):
        def interrupted():
            raise SystemExit

        self.outcomes = [interrupted, "ok"]
        with self.assertRaises(SystemExit):
            self.cache.get()
        self.clock.now += WINDOW_SECONDS
        self.assertEqual(self.cache.get(), "ok")

    def test_previous_answer_is_served_during_a_refresh_only_while_recent(self):
        self.outcomes = ["ok"]
        self.cache.get()
        self.clock.now += WINDOW_SECONDS
        thread, release = self.stuck_refresh("recovered")

        # This refresh's event only: the background thread waits on an Event too.
        done = self.cache._running[1]
        with mock.patch.object(done, "wait") as wait:
            self.assertEqual(self.cache.get(), "ok")
        wait.assert_not_called()
        self.clock.now += STALE_LIMIT_SECONDS - WINDOW_SECONDS
        self.assertEqual(self.cache.get(), "unconfirmed")
        self.assertEqual(self.calls, 2)

        release.set()
        thread.join(5)
        self.assertEqual(self.cache.get(), "recovered")

    def test_cold_followers_receive_the_answer_of_the_running_refresh(self):
        _, release = self.stuck_refresh("ok")
        threading.Timer(0.2, release.set).start()

        self.assertEqual(self.cache.get(), "ok")
        self.assertEqual(self.calls, 1)

    def test_followers_of_an_expired_answer_wait_for_the_running_refresh(self):
        self.outcomes = ["old"]
        self.cache.get()
        self.clock.now += STALE_LIMIT_SECONDS
        _, release = self.stuck_refresh("ok")
        threading.Timer(0.2, release.set).start()

        self.assertEqual(self.cache.get(), "ok")
        self.assertEqual(self.calls, 2)

    def test_no_caller_waits_once_the_refresh_wait_has_passed(self):
        self.stuck_refresh("ok")
        self.clock.now += REFRESH_WAIT_SECONDS
        done = self.cache._running[1]
        with mock.patch.object(done, "wait") as wait:
            self.assertEqual(self.cache.get(), "unconfirmed")

        self.assertEqual(wait.call_args.args[0], 0)
