"""Metrics and load state: aggregation, access, hysteresis, counters."""

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock, skipUnless

from celery import shared_task
from django.contrib.auth.models import User
from django.db import DatabaseError, OperationalError, connection, transaction
from django.db.backends.signals import connection_created
from django.test import (
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
)
from django.utils import timezone

from common import db_metrics, metrics, metrics_store, pressure
from common.admission import AdmissionController
from common.breaker import CircuitBreaker
from common.connection_budget import Budget
from common.metrics_http import MetricsMiddleware
from common.models import NotificationOutbox
from config import gunicorn_conf
from ops import health_probe, pressure_collect
from ops.pressure_collect import collect_aggregate_drift, collect_load
from orders._deadlock import with_deadlock_retries
from orders.models import Order, PaymentEvent, Refund
from orders.replay import replay_recorded_refunds
from orders.state import WEBHOOK_EVENT_CAPTURED, WEBHOOK_EVENT_REFUNDED
from products.models import Product, ProductVariant

BACKEND = Path(__file__).resolve().parent.parent


@shared_task(name="tests.pressure.commit_fails")
def commit_fails():
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("INSERT INTO metric_commit_probe VALUES (1)")


@shared_task(name="tests.pressure.connect_refused")
def connect_refused():
    raise OperationalError("connection to server failed: Connection refused")


def sample(name, **labels):
    return metrics.REGISTRY.get_sample_value(name, labels) or 0


def run_python(directory, code):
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


def worker_code(slot):
    return (
        "from config import gunicorn_conf as conf\n"
        "from types import SimpleNamespace\n"
        f"conf.post_fork(None, SimpleNamespace(metrics_slot={slot}))\n"
        "from common import metrics\n"
        "metrics.REQUESTS.labels('money', '2xx').inc()\n"
        "metrics.INFLIGHT.set(3)\n"
    )


def scrape(server):
    url = f"http://127.0.0.1:{server.server_port}/metrics"
    with urllib.request.urlopen(url, timeout=10) as response:
        return response.read().decode()


def scrape_when_free(server):
    """A slot frees a moment after its peer sees the close."""
    deadline = time.monotonic() + 5
    while True:
        try:
            return scrape(server)
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


class MultiprocessTests(SimpleTestCase):
    """Two real worker processes, then a third after a recycle."""

    def render(self, directory):
        return run_python(
            directory,
            "from common import metrics; print(metrics.render().decode())",
        )

    def test_values_merge_across_processes_and_survive_a_recycle(self):
        line = 'cartwright_http_requests_total{class="money",status="2xx"} '
        with tempfile.TemporaryDirectory() as directory:
            run_python(directory, worker_code(0))
            run_python(directory, worker_code(1))
            text = self.render(directory)
            self.assertIn(line + "2.0", text)
            self.assertIn("cartwright_admission_inflight 6.0", text)

            with mock.patch.dict(os.environ, {"PROMETHEUS_MULTIPROC_DIR": directory}):
                gunicorn_conf.child_exit(None, SimpleNamespace(metrics_slot=0))
            self.assertIn("cartwright_admission_inflight 3.0", self.render(directory))

            before = set(Path(directory).glob("counter_*.db"))
            run_python(directory, worker_code(0))
            self.assertEqual(set(Path(directory).glob("counter_*.db")), before)
            self.assertIn(line + "3.0", self.render(directory))

    def test_a_new_worker_takes_the_lowest_free_slot(self):
        live = {1: SimpleNamespace(metrics_slot=0), 2: SimpleNamespace(metrics_slot=2)}
        worker = SimpleNamespace()
        gunicorn_conf.pre_fork(SimpleNamespace(WORKERS=live), worker)
        self.assertEqual(worker.metrics_slot, 1)


class ScrapeListenerTests(SimpleTestCase):
    def test_the_app_port_no_longer_serves_metrics(self):
        self.assertEqual(self.client.get("/metrics").status_code, 404)

    def test_the_internal_listener_serves_the_directory_without_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            run_python(directory, worker_code(0))
            server = self.listener(directory)
            self.assertIn(
                'cartwright_http_requests_total{class="money",status="2xx"} 1.0',
                scrape(server),
            )

    def test_an_unreadable_file_is_left_out_of_a_scrape(self):
        with tempfile.TemporaryDirectory() as directory:
            run_python(directory, worker_code(0))
            Path(directory, "counter_7.db").write_bytes(b"garbage!" * 64)
            server = self.listener(directory)
            with self.assertLogs("common.metrics_store", "WARNING"):
                body = scrape(server)
            self.assertIn("cartwright_http_requests_total", body)

    def test_a_taken_port_costs_only_the_listener(self):
        with socket.socket() as holder:
            holder.bind(("127.0.0.1", 0))
            holder.listen()
            port = holder.getsockname()[1]
            with self.assertLogs("common.metrics_store", "WARNING"):
                self.assertIsNone(metrics_store.serve("/nonexistent", port))

    def listener(self, directory):
        server = metrics_store.serve(directory, 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server


class ListenerLimitTests(SimpleTestCase):
    """The listener shares the gunicorn master's file descriptors."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = temporary.name

    def start(self, seconds):
        for name, value in (("MAX_CONNECTIONS", 2), ("CONNECTION_SECONDS", seconds)):
            patcher = mock.patch.object(metrics_store, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        server = metrics_store.serve(self.directory, 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def peer(self, server, patience=5):
        peer = socket.create_connection(("127.0.0.1", server.server_port), 5)
        peer.settimeout(patience)
        self.addCleanup(peer.close)
        return peer

    def test_a_connection_past_the_cap_is_closed_at_once(self):
        server = self.start(seconds=60)
        held = [self.peer(server, patience=0.2) for _ in range(2)]
        self.assertEqual(self.peer(server).recv(1), b"")
        for peer in held:
            with self.assertRaises(TimeoutError):
                peer.recv(1)

    def test_idle_and_trickling_peers_are_dropped_and_scrapes_resume(self):
        server = self.start(seconds=0.5)
        idle, trickling = self.peer(server), self.peer(server)
        trickling.sendall(b"GET /met")
        self.assertEqual(idle.recv(1), b"")
        # Any reply to the half request is fine; the connection must end.
        while trickling.recv(1024):
            pass
        scrape_when_free(server)


class WorkerStartTests(SimpleTestCase):
    def test_the_master_starts_the_listener_when_ready(self):
        with mock.patch.dict(os.environ, {"PROMETHEUS_MULTIPROC_DIR": "/metrics"}):
            with mock.patch.object(metrics_store, "serve") as serve:
                gunicorn_conf.when_ready(None)
        serve.assert_called_once_with("/metrics")


class BrokenDirectoryTests(SimpleTestCase):
    """A metrics fault costs metrics, never a worker or a request."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = temporary.name

    def test_garbage_in_a_slot_file_is_discarded_and_counting_resumes(self):
        Path(self.directory, "counter_0.db").write_bytes(b"garbage!" * 64)
        run_python(self.directory, worker_code(0))
        rendered = run_python(
            self.directory,
            "from common import metrics; print(metrics.render().decode())",
        )
        self.assertIn('{class="money",status="2xx"} 1.0', rendered)

    def test_an_unusable_directory_still_boots_and_counts_in_memory(self):
        not_a_directory = Path(self.directory, "file")
        not_a_directory.write_text("")
        output = run_python(
            str(not_a_directory),
            "from config import gunicorn_conf as conf\n"
            "from types import SimpleNamespace\n"
            "conf.on_starting(None)\n"
            "conf.when_ready(None)\n"
            "conf.post_fork(None, SimpleNamespace(metrics_slot=0))\n"
            "from common import metrics\n"
            "metrics.REQUESTS.labels('money', '2xx').inc()\n"
            "print(metrics.render().decode())\n",
        )
        self.assertIn('{class="money",status="2xx"} 1.0', output)

    def test_a_failing_write_keeps_the_count_in_memory(self):
        output = run_python(
            self.directory,
            "from prometheus_client import values\n"
            "from common import metrics\n"
            "shed = metrics.SHED.labels('cart', 'evicted')\n"
            "shed.inc()\n"
            "values.close_all_multiprocess_files()\n"
            "shed.inc()\n"
            "print('served')\n",
        )
        self.assertIn("served", output)

    def test_a_file_that_cannot_be_opened_later_does_not_reach_the_caller(self):
        output = run_python(
            self.directory,
            "import os, shutil\n"
            "from common import metrics\n"
            "shutil.rmtree(os.environ['PROMETHEUS_MULTIPROC_DIR'])\n"
            "metrics.BREAKER_OPEN_UNTIL.labels('x').set(1)\n"
            "metrics.SHED.labels('cart', 'evicted').inc()\n"
            "print('served')\n",
        )
        self.assertIn("served", output)


class LoadStateTests(SimpleTestCase):
    databases = {"default"}

    def setUp(self):
        # A breaker some earlier test left refusing would count as load here.
        metrics.BREAKER_OPEN_UNTIL.clear()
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

    def test_a_state_last_sampled_long_ago_is_forgotten(self):
        self.usage.return_value = (99, 100)
        self.assertEqual(pressure.current(now=1000)["state"], "overloaded")
        self.usage.return_value = (10, 100)
        self.assertEqual(pressure.current(now=4600)["state"], "ok")

    def test_a_failing_sample_never_reaches_the_probe(self):
        with mock.patch.object(pressure, "read_totals", side_effect=RuntimeError):
            with self.assertLogs("common.pressure", "WARNING"):
                self.assertEqual(pressure.current(now=1000)["state"], "ok")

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
            health_probe.public_health.reset()
            with (
                mock.patch.object(
                    health_probe, "get_public_health", return_value=payload
                ),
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


class BreakerGaugeTests(SimpleTestCase):
    """The gauge is 1 only while the breaker really refuses calls."""

    def setUp(self):
        self.now = time.time()
        self.breaker = CircuitBreaker(
            "gauge-test", threshold=1, open_for=30, clock=lambda: self.now
        )
        self.breaker.reset()
        self.addCleanup(self.breaker.reset)

    def exported(self):
        for family in metrics.registry().collect():
            if family.name == "cartwright_breaker_open":
                return {s.labels["name"]: s.value for s in family.samples}["gauge-test"]

    def test_a_quiet_breaker_closes_by_itself(self):
        self.now -= 300
        self.breaker.record_failure()
        self.assertEqual(self.exported(), 0)
        self.now += 300
        self.breaker.record_failure()
        self.assertEqual(self.exported(), 1)

    def test_a_probe_reports_open_until_its_verdict(self):
        self.breaker.record_failure()
        self.assertEqual(self.exported(), 1)
        for verdict in (self.breaker.release_probe, self.breaker.record_success):
            self.now += 31
            self.assertTrue(self.breaker.allow())
            self.assertEqual(self.exported(), 1)
            verdict()
            self.assertEqual(self.exported(), 0)


class AdmissionCounterTests(SimpleTestCase):
    def test_an_evicted_waiter_is_counted_as_shed(self):
        def count():
            name = "cartwright_admission_shed_total"
            return sample(name, reason="evicted", **{"class": "admin"})

        gate = AdmissionController(
            global_limit=5,
            reserved=1,
            class_limits={"admin": 1},
            wait_seconds=2,
            protected_wait_seconds=2,
            max_waiters=1,
        )
        gate.acquire("admin")
        before = count()
        waiting = threading.Thread(target=gate.acquire, args=("admin",))
        waiting.start()
        while gate.snapshot()["waiters"] != 1:
            time.sleep(0.01)
        money = [gate.acquire("money") for _ in range(4)]
        payer = threading.Thread(target=gate.acquire, args=("money",))
        payer.start()
        waiting.join(5)
        self.assertEqual(count() - before, 1)
        gate.release(money[0])
        payer.join(5)


class PagedSeriesTests(SimpleTestCase):
    def test_admitted_money_requests_exist_at_zero_from_the_start(self):
        metrics.ADMITTED.clear()
        MetricsMiddleware(lambda request: None)
        value = metrics.REGISTRY.get_sample_value(
            "cartwright_admission_admitted_total", {"class": "money"}
        )
        self.assertEqual(value, 0)

    def test_every_money_shed_reason_exists_at_zero_from_the_start(self):
        metrics.SHED.clear()
        MetricsMiddleware(lambda request: None)
        for reason in ("no_thread", "pool_full", "queue_full", "wait_timeout"):
            with self.subTest(reason=reason):
                value = metrics.REGISTRY.get_sample_value(
                    "cartwright_admission_shed_total",
                    {"class": "money", "reason": reason},
                )
                self.assertEqual(value, 0)


class DbCounterTests(SimpleTestCase):
    def refused(self):
        name = "cartwright_db_errors_total"
        return sample(name, code="connection", **{"class": "task"})

    def test_an_error_seen_by_two_layers_counts_once(self):
        before = self.refused()
        error = OperationalError("connection refused")
        db_metrics.count_db_error(error)
        db_metrics.count_db_error(error)
        self.assertEqual(self.refused() - before, 1)

    def test_a_task_that_cannot_connect_is_counted(self):
        before = self.refused()
        self.assertTrue(connect_refused.apply().failed())
        self.assertEqual(self.refused() - before, 1)

    def test_a_reconnect_inside_execute_wrapper_keeps_the_counter(self):
        def temporary(execute, *args):
            return execute(*args)

        saved = list(connection.execute_wrappers)
        self.addCleanup(connection.execute_wrappers.__setitem__, slice(None), saved)
        connection.execute_wrappers.clear()
        with connection.execute_wrapper(temporary):
            connection_created.send(sender=type(connection), connection=connection)
        self.assertEqual(connection.execute_wrappers, [db_metrics._count_query_errors])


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

    def test_a_commit_failure_in_a_task_is_counted(self):
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE metric_commit_probe (x int)")
            cursor.execute(
                "CREATE FUNCTION metric_commit_fail() RETURNS trigger"
                " LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION"
                " USING ERRCODE = '40001'; END $$"
            )
            cursor.execute(
                "CREATE CONSTRAINT TRIGGER probe AFTER INSERT ON"
                " metric_commit_probe DEFERRABLE INITIALLY DEFERRED"
                " FOR EACH ROW EXECUTE FUNCTION metric_commit_fail()"
            )
        self.addCleanup(self.drop_probe)

        def count():
            name = "cartwright_db_errors_total"
            return sample(name, code="40001", **{"class": "task"})

        before = count()
        self.assertTrue(commit_fails.apply().failed())
        self.assertEqual(count() - before, 1)

    def drop_probe(self):
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE metric_commit_probe")
            cursor.execute("DROP FUNCTION metric_commit_fail()")

    def test_a_lock_timeout_is_counted(self):
        holder = connection.copy()
        self.addCleanup(holder.close)
        self.addCleanup(connection.close)
        with holder.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(71166)")
        self.failing("55P03", "SET lock_timeout = 50", "SELECT pg_advisory_lock(71166)")


class CollectTests(TestCase):
    def budget_gauges(self, budget):
        metrics.DB_CONNECTION_BUDGET.clear()
        with mock.patch.object(pressure_collect, "current_budget", return_value=budget):
            collect_load()
        return {
            state: metrics.REGISTRY.get_sample_value(
                "cartwright_db_connection_budget", {"state": state}
            )
            for state in ("available", "per_release", "connections")
        }

    def test_the_connection_budget_is_exported(self):
        self.assertEqual(
            self.budget_gauges(Budget(2, 4, 3, available=90, per_release=40)),
            {"available": 90, "per_release": 40, "connections": 11},
        )

    def test_an_unknown_budget_exports_no_false_zero(self):
        self.assertEqual(
            self.budget_gauges(Budget(2, 4, 2)),
            {"available": None, "per_release": None, "connections": 10},
        )

    def test_backlog_depth_and_age(self):
        row = NotificationOutbox.objects.create(event_type="x", dedup_key="a")
        NotificationOutbox.objects.filter(pk=row.pk).update(
            created_at=timezone.now() - timedelta(hours=1)
        )
        PaymentEvent.objects.create(
            event_id="e1",
            event_type=WEBHOOK_EVENT_CAPTURED,
            payload={},
            order=Order.objects.create(
                user=User.objects.create_user("queued"), total_amount=10
            ),
        )
        collect_load()

        def gauge(name, queue):
            return sample(f"cartwright_backlog_{name}", queue=queue)

        self.assertEqual(gauge("depth", "notification_outbox"), 1)
        self.assertGreaterEqual(
            gauge("oldest_age_seconds", "notification_outbox"), 3600
        )
        self.assertEqual(gauge("depth", "payment_events"), 1)

    def gauge(self, name, queue):
        return sample(f"cartwright_backlog_{name}", queue=queue)

    def test_an_expired_outbox_row_is_not_owed(self):
        NotificationOutbox.objects.create(
            event_type="x",
            dedup_key="old",
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        collect_load()
        self.assertEqual(self.gauge("depth", "notification_outbox"), 0)

    def refund(self, payment, refund_id="rfnd_1"):
        entity = {"payment_id": payment, "amount": 500}
        if refund_id:
            entity["id"] = refund_id
        event = PaymentEvent.objects.create(
            event_id=f"e-{payment}-{refund_id}",
            event_type=WEBHOOK_EVENT_REFUNDED,
            gateway_payment_id=payment,
            amount=Decimal("5.00"),
            payload={"payload": {"refund": {"entity": entity}}},
        )
        PaymentEvent.objects.filter(pk=event.pk).update(
            created_at=timezone.now() - timedelta(hours=2)
        )
        return event

    def paid_order(self, payment):
        return Order.objects.create(
            user=User.objects.create_user(payment),
            order_number=payment,
            total_amount=Decimal("10.00"),
            razorpay_payment_id=payment,
            payment_status="captured",
        )

    def test_a_refund_no_drain_can_book_waits_without_paging(self):
        unknown = self.refund("pay_unknown")
        self.paid_order("pay_known")
        self.refund("pay_known", refund_id="")
        other = self.paid_order("pay_other")
        Refund.objects.create(
            order=other,
            amount=Decimal("1.00"),
            status=Refund.Status.PROCESSED,
            gateway_refund_id="rfnd_taken",
        )
        self.refund("pay_known", refund_id="rfnd_taken")
        replay_recorded_refunds()
        collect_load()

        self.assertEqual(self.gauge("depth", "payment_events"), 0)
        self.assertEqual(self.gauge("oldest_age_seconds", "payment_events"), 0)
        self.assertEqual(self.gauge("waiting", "payment_events"), 3)
        unknown.refresh_from_db()
        self.assertEqual(unknown.outcome, PaymentEvent.Outcome.RECORDED)

    def test_a_bookable_refund_is_owed_until_the_drain_runs(self):
        self.paid_order("pay_known")
        self.refund("pay_known")
        collect_load()
        self.assertEqual(self.gauge("depth", "payment_events"), 1)
        self.assertGreaterEqual(
            self.gauge("oldest_age_seconds", "payment_events"), 7200
        )
        self.assertEqual(self.gauge("waiting", "payment_events"), 0)
        replay_recorded_refunds()
        collect_load()
        self.assertEqual(self.gauge("depth", "payment_events"), 0)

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
        ticked = sample("cartwright_collect_timestamp_seconds", collector="drift")
        self.assertAlmostEqual(ticked, time.time(), delta=60)
