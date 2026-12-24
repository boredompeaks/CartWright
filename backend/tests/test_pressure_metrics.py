"""Metrics and load state: aggregation, access, hysteresis, counters."""

import os
import subprocess
import sys
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock, skipUnless

from django.db import DatabaseError, OperationalError, connection
from django.test import (
    RequestFactory,
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
)
from django.utils import timezone

from common import metrics, pressure
from common.admission import AdmissionController
from common.metrics_http import MetricsMiddleware
from common.metrics_server import application
from common.models import NotificationOutbox
from config import gunicorn_conf
from ops import views as ops_views
from ops.pressure_collect import collect_aggregate_drift, collect_load
from orders._deadlock import with_deadlock_retries
from orders.models import PaymentEvent
from orders.state import WEBHOOK_EVENT_CAPTURED
from products.models import Product, ProductVariant

BACKEND = Path(__file__).resolve().parent.parent
TOKEN = "scrape-token"


def sample(name, **labels):
    return metrics.REGISTRY.get_sample_value(name, labels) or 0


class MultiprocessTests(SimpleTestCase):
    """Two real worker processes, then a third after a recycle."""

    def run_python(self, directory, code):
        env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": directory}
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=BACKEND,
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout

    def worker(self, directory, slot):
        self.run_python(
            directory,
            "from config import gunicorn_conf as conf\n"
            "from types import SimpleNamespace\n"
            f"conf.post_fork(None, SimpleNamespace(metrics_slot={slot}))\n"
            "from common import metrics\n"
            "metrics.REQUESTS.labels('money', '2xx').inc()\n"
            "metrics.INFLIGHT.set(3)\n",
        )

    def render(self, directory):
        return self.run_python(
            directory,
            "from common import metrics; print(metrics.render().decode())",
        )

    def test_values_merge_across_processes_and_survive_a_recycle(self):
        line = 'cartwright_http_requests_total{class="money",status="2xx"} '
        with tempfile.TemporaryDirectory() as directory:
            self.worker(directory, 0)
            self.worker(directory, 1)
            text = self.render(directory)
            self.assertIn(line + "2.0", text)
            self.assertIn("cartwright_admission_inflight 6.0", text)

            with mock.patch.dict(os.environ, {"PROMETHEUS_MULTIPROC_DIR": directory}):
                gunicorn_conf.child_exit(None, SimpleNamespace(metrics_slot=0))
            self.assertIn("cartwright_admission_inflight 3.0", self.render(directory))

            before = set(Path(directory).glob("counter_*.db"))
            self.worker(directory, 0)
            self.assertEqual(set(Path(directory).glob("counter_*.db")), before)
            self.assertIn(line + "3.0", self.render(directory))

    def test_a_new_worker_takes_the_lowest_free_slot(self):
        live = {1: SimpleNamespace(metrics_slot=0), 2: SimpleNamespace(metrics_slot=2)}
        worker = SimpleNamespace()
        gunicorn_conf.pre_fork(SimpleNamespace(WORKERS=live), worker)
        self.assertEqual(worker.metrics_slot, 1)


@override_settings(METRICS_TOKEN=TOKEN)
class ScrapeAccessTests(SimpleTestCase):
    def get(self, **headers):
        def saturated(request):
            raise AssertionError("/metrics must not reach admission or the views")

        request = RequestFactory().get("/metrics", **headers)
        return MetricsMiddleware(saturated)(request)

    def test_only_a_direct_token_holder_is_answered(self):
        bearer = f"Bearer {TOKEN}"
        self.assertEqual(self.get().status_code, 404)
        self.assertEqual(self.get(HTTP_AUTHORIZATION="Bearer no").status_code, 404)
        for header in ("HTTP_X_FORWARDED_FOR", "HTTP_CF_CONNECTING_IP"):
            proxied = self.get(HTTP_AUTHORIZATION=bearer, **{header: "203.0.113.9"})
            self.assertEqual(proxied.status_code, 404)
        answer = self.get(HTTP_AUTHORIZATION=bearer, HTTP_HOST="backend:8000")
        self.assertEqual(answer.status_code, 200)
        self.assertIn(b"cartwright_admission_shed_total", answer.content)

    @override_settings(METRICS_TOKEN="")
    def test_no_token_configured_refuses_everyone(self):
        self.assertEqual(self.get(HTTP_AUTHORIZATION="Bearer ").status_code, 404)

    def test_the_full_stack_answers_an_internal_host(self):
        response = self.client.get(
            "/metrics",
            HTTP_AUTHORIZATION=f"Bearer {TOKEN}",
            HTTP_HOST="backend:8000",
        )
        self.assertEqual(response.status_code, 200)

    def test_the_worker_listener_applies_the_same_gate(self):
        def status(**environ):
            seen = []
            application(
                {"PATH_INFO": "/metrics", **environ},
                lambda line, headers: seen.append(line),
            )
            return seen[0]

        self.assertEqual(status(), "404 Not Found")
        self.assertEqual(status(HTTP_AUTHORIZATION=f"Bearer {TOKEN}"), "200 OK")


class LoadStateTests(SimpleTestCase):
    databases = {"default"}

    def setUp(self):
        pressure.reset()
        self.addCleanup(pressure.reset)
        patcher = mock.patch.object(
            pressure, "db_connection_usage", return_value=(10, 100)
        )
        self.usage = patcher.start()
        self.addCleanup(patcher.stop)

    def test_shed_money_overloads_then_recovers_only_after_the_calm_spell(self):
        self.assertEqual(pressure.current(now=1000)["state"], "ok")
        gate = AdmissionController(1, wait_seconds=0, protected_wait_seconds=0)
        gate.acquire("money")
        self.assertFalse(gate.acquire("money"))

        busy = pressure.current(now=1010)
        self.assertEqual(busy["state"], "overloaded")
        self.assertEqual(busy["reasons"], ["shedding money requests"])
        # The window has moved past the shed; the state holds, then falls.
        for now in (1075, 1100, 1134):
            self.assertEqual(pressure.current(now=now)["state"], "overloaded")
        self.assertEqual(pressure.current(now=1140)["state"], "ok")

    def test_connections_near_the_limit_are_reported(self):
        self.usage.return_value = (85, 100)
        state = pressure.current(now=2000)
        self.assertEqual(state["state"], "busy")
        self.assertEqual(state["reasons"], ["connections 85% used"])

    def test_thresholds(self):
        calm = {"admitted": 1000, "shed": {}, "errors": {}, "exhausted": 0}
        cases = [
            ({"shed": {"cart": 4}}, 0),
            ({"shed": {"cart": 5}}, 1),
            ({"shed": {"cart": 400}}, 2),
            ({"errors": {"55P03": 4}}, 0),
            ({"errors": {"57014": 5}}, 1),
            ({"errors": {"55P03": 30}}, 2),
            ({"errors": {"53300": 1}}, 2),
            ({"exhausted": 1}, 1),
        ]
        for change, level in cases:
            with self.subTest(change=change):
                self.assertEqual(
                    pressure.assess({**calm, **change}, [], None)[0], level
                )
        self.assertEqual(
            pressure.assess(calm, ["catalogue"], None),
            (1, ["catalogue breaker open"]),
        )

    def test_health_reports_load_without_changing_its_status_code(self):
        overloaded = {"state": "overloaded"}
        for status, code in (("ok", 200), ("degraded", 503)):
            payload = {"status": status, "checks": {"database": True}}
            with (
                mock.patch.object(ops_views, "get_health", return_value=payload),
                mock.patch.object(pressure, "current", return_value=overloaded),
            ):
                response = self.client.get("/health/")
            self.assertEqual(response.status_code, code)
            self.assertEqual(response.json()["load"], "overloaded")


class CounterTests(SimpleTestCase):
    def test_retries_and_exhaustion_are_counted_by_operation(self):
        def writer():
            raise OperationalError("deadlock detected")

        operation = "CounterTests.test_retries_and_exhaustion_are_counted_by_operation"
        with mock.patch.object(metrics, "retried_operation", return_value=operation):
            with self.assertRaises(OperationalError):
                with_deadlock_retries(writer, attempts=2)
        self.assertEqual(
            sample("cartwright_deadlock_retries_total", operation=operation), 1
        )
        self.assertEqual(
            sample(
                "cartwright_deadlock_retry_exhausted_total",
                operation=operation,
                money="true",
            ),
            1,
        )


@skipUnless(connection.vendor == "postgresql", "SQLSTATEs need PostgreSQL")
class PostgresErrorTests(TransactionTestCase):
    def failing(self, code, *statements):
        before = sample("cartwright_db_errors_total", code=code, **{"class": "task"})
        with self.assertRaises(DatabaseError):
            with connection.cursor() as cursor:
                for statement in statements:
                    cursor.execute(statement)
        after = sample("cartwright_db_errors_total", code=code, **{"class": "task"})
        self.assertEqual(after - before, 1)

    def test_a_statement_timeout_is_counted(self):
        self.addCleanup(connection.close)
        self.failing("57014", "SET statement_timeout = 50", "SELECT pg_sleep(2)")

    def test_a_lock_timeout_is_counted(self):
        holder = connection.copy()
        self.addCleanup(holder.close)
        self.addCleanup(connection.close)
        with holder.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(71166)")
        self.failing("55P03", "SET lock_timeout = 50", "SELECT pg_advisory_lock(71166)")


class CollectTests(TestCase):
    def test_backlog_depth_and_age(self):
        row = NotificationOutbox.objects.create(event_type="x", dedup_key="a")
        NotificationOutbox.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(hours=1)
        )
        PaymentEvent.objects.create(
            event_id="e1", event_type=WEBHOOK_EVENT_CAPTURED, payload={}
        )
        collect_load()

        def gauge(name, queue):
            return sample(f"cartwright_backlog_{name}", queue=queue)

        self.assertEqual(gauge("depth", "notification_outbox"), 1)
        self.assertGreaterEqual(
            gauge("oldest_age_seconds", "notification_outbox"), 3600
        )
        self.assertEqual(gauge("depth", "payment_events"), 1)

    def test_aggregate_drift_counts_only_disagreeing_products(self):
        def product(name):
            return Product.objects.create(
                name=name,
                slug=name,
                description="d",
                price=Decimal("10.00"),
                size=50,
                category="Floral",
            )

        product("plain")
        varied = product("varied")
        ProductVariant.objects.create(
            product=varied, name="v", sku="v-1", price=Decimal("5.00"), stock=1
        )
        collect_aggregate_drift()
        drift = "cartwright_variant_aggregate_drift_products"
        self.assertEqual(sample(drift, scope="catalogue"), 0)

        Product.objects.filter(pk=varied.pk).update(variant_min_price=None)
        collect_aggregate_drift()
        self.assertEqual(sample(drift, scope="catalogue"), 1)
