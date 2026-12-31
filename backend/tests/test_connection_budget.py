"""Connection budget: web and Celery sizes from database limits and the machine."""

import socket
import struct
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

import psycopg
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase

from common import capacity
from common import connection_budget as budget_module
from config.celery import size_worker_pool


def sizes(budget):
    return budget.web_workers, budget.web_threads, budget.celery_concurrency


class PlanTests(SimpleTestCase):
    def test_small_normal_and_huge(self):
        # (slots free, cores, MB) -> (web workers, threads, celery), per release
        cases = (
            ((22, 1, 1024), (1, 6, 2), 8),
            ((97, 2, 4096), (2, 6, 2), 44),
            ((97, 4, 8192), (4, 6, 4), 44),
            ((4997, 64, 262144), (16, 6, 8), 2249),
        )
        for args, expected, per_release in cases:
            with self.subTest(args=args):
                budget = budget_module.plan(*args, {})
                self.assertEqual(sizes(budget), expected)
                self.assertEqual(budget.per_release, per_release)
                self.assertTrue(budget.fits)

    def test_a_fraction_of_a_cpu_never_adds_a_process(self):
        # cpu share -> (web workers, threads, celery)
        for cores, expected in ((0.5, (2, 6, 2)), (3.9, (3, 6, 3))):
            with self.subTest(cores=cores):
                budget = budget_module.plan(197, cores, 16384, {})
                self.assertEqual(sizes(budget), expected)
                # gunicorn refuses "--workers 3.0".
                self.assertEqual({type(n) for n in sizes(budget)}, {int})

    def test_scarce_connections_shrink_celery_before_web(self):
        budget = budget_module.plan(15, 8, 16384, {})
        self.assertEqual(sizes(budget), (1, 4, 1))

    def test_scarce_connections_thin_threads_to_four_before_dropping_workers(self):
        # slots free -> (web workers, threads, celery) on two cores
        cases = (
            (21, (1, 6, 2)),
            (27, (2, 4, 2)),
            (31, (2, 5, 2)),
            (35, (2, 6, 2)),
            (17, (1, 5, 1)),
            (13, (1, 3, 1)),
        )
        for available, expected in cases:
            with self.subTest(available=available):
                budget = budget_module.plan(available, 2, 4096, {})
                self.assertEqual(sizes(budget), expected)
                self.assertTrue(budget.fits)

    def test_memory_bounds_a_many_core_box(self):
        self.assertEqual(sizes(budget_module.plan(497, 32, 1024, {})), (2, 6, 3))

    def test_override_wins(self):
        env = {
            "GUNICORN_WORKERS": "3",
            "GUNICORN_THREADS": "6",
            "CELERY_WORKER_CONCURRENCY": "5",
        }
        for available in (None, 9, 497):
            with self.subTest(available=available):
                budget = budget_module.plan(available, 1, 1024, env)
                self.assertEqual(sizes(budget), (3, 6, 5))

    def test_unreachable_database_gives_the_default_and_no_secret_in_log(self):
        env = {"DATABASE_URL": "postgres://u:s3cret@127.0.0.1:1/db"}
        with self.assertLogs(budget_module.logger, "WARNING") as logs:
            budget = budget_module.compute_budget(env)
        self.assertEqual(sizes(budget), (2, 6, 2))
        self.assertIsNone(budget.available)
        self.assertNotIn("s3cret", "".join(logs.output))

    def test_thread_count_too_small_for_search_and_cart_is_warned_once(self):
        # 13 free slots leave web three threads, 12 leave it two.
        for available, threads in ((13, 3), (12, 2)):
            with self.subTest(available=available):
                with patch.object(
                    budget_module, "read_available", return_value=available
                ):
                    with self.assertLogs(budget_module.logger, "WARNING") as logs:
                        budget_module.compute_budget({})
                (line,) = [out for out in logs.output if out.startswith("WARNING")]
                self.assertIn(f"only {threads} web threads", line)
                self.assertIn("too few database connections are free", line)

    def test_no_small_pool_warning_for_an_ample_or_chosen_thread_count(self):
        for available, env in ((97, {}), (13, {"GUNICORN_THREADS": "2"})):
            with self.subTest(available=available, env=env):
                with patch.object(
                    budget_module, "read_available", return_value=available
                ):
                    with self.assertNoLogs(budget_module.logger, "WARNING"):
                        budget_module.compute_budget(env)

    def test_budget_below_the_minimum_is_said_out_loud(self):
        with patch.object(budget_module, "read_available", return_value=6):
            with self.assertLogs(budget_module.logger, "ERROR") as logs:
                budget = budget_module.compute_budget({})
        self.assertEqual(sizes(budget), (1, 2, 1))
        self.assertIn("does not fit", logs.output[0])

    def test_ten_free_slots_keep_the_floor_and_warn_of_the_rolling_release(self):
        with patch.object(budget_module, "read_available", return_value=10):
            with self.assertLogs(budget_module.logger, "ERROR") as logs:
                budget = budget_module.compute_budget({})
        self.assertEqual(sizes(budget), (1, 2, 1))
        self.assertIn("a rolling release will not fit", logs.output[0])
        self.assertTrue(budget_module.plan(11, 2, 4096, {}).fits)

    def test_the_tightest_of_cgroup_and_host_memory_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            cgroup, meminfo = Path(tmp) / "memory.max", Path(tmp) / "meminfo"
            cgroup.write_text(str(512 * 2**20))
            meminfo.write_text("MemTotal: 8192000 kB\n")
            with patch.object(capacity, "CGROUP_V2_MEMORY_MAX", cgroup):
                with patch.object(capacity, "CGROUP_V1_MEMORY_LIMIT", Path(tmp) / "no"):
                    with patch.object(capacity, "MEMINFO", meminfo):
                        self.assertEqual(capacity.detect_memory_mb(), 512)

    def test_celery_worker_takes_its_concurrency_from_the_budget(self):
        conf = SimpleNamespace(worker_concurrency=None)
        with patch.object(budget_module, "compute_budget") as compute:
            compute.return_value = budget_module.Budget(1, 4, 3)
            budget_module.reset_budget()
            self.addCleanup(budget_module.reset_budget)
            size_worker_pool(conf=conf)
        self.assertEqual(conf.worker_concurrency, 3)


def _serve_startup_then_nothing(listener):
    """Speak just enough PostgreSQL to be connected to, then ignore the query."""

    def message(kind, body):
        return kind + struct.pack("!I", len(body) + 4) + body

    client, _ = listener.accept()
    with client:
        while data := client.recv(8192):
            code = struct.unpack("!I", data[4:8])[0] if len(data) >= 8 else 0
            if code in (80877103, 80877104):  # SSL and GSS: refused
                client.sendall(b"N")
            elif code == 196608:  # protocol 3.0 startup
                client.sendall(
                    message(b"R", struct.pack("!I", 0))
                    + message(b"S", b"client_encoding\0UTF8\0")
                    + message(b"Z", b"I")
                )


class UnresponsiveDatabaseTests(SimpleTestCase):
    def listener(self):
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        return listener, f"postgres://u:p@127.0.0.1:{listener.getsockname()[1]}/db"

    def test_a_server_that_never_answers_the_query_is_unreachable(self):
        listener, url = self.listener()
        server = threading.Thread(
            target=_serve_startup_then_nothing, args=(listener,), daemon=True
        )
        server.start()
        result = []
        lookup = threading.Thread(
            target=lambda: result.append(budget_module.read_available(url)),
            daemon=True,
        )
        with patch.object(budget_module, "LOOKUP_TIMEOUT_SECONDS", 1, create=True):
            with self.assertLogs(budget_module.logger, "WARNING"):
                lookup.start()
                lookup.join(10)
        self.assertEqual(result, [None])
        # The abandoned connection is closed, not left holding a slot.
        server.join(5)
        self.assertFalse(server.is_alive())

    def test_a_silent_server_is_left_at_the_connect_timeout(self):
        _, url = self.listener()
        started = time.monotonic()
        with patch.object(budget_module, "CONNECT_TIMEOUT_SECONDS", 2):
            with patch.object(budget_module, "LOOKUP_TIMEOUT_SECONDS", 20, create=True):
                with self.assertLogs(budget_module.logger, "WARNING") as logs:
                    self.assertIsNone(budget_module.read_available(url))
        self.assertIn("ConnectionTimeout", logs.output[0])
        self.assertLess(time.monotonic() - started, 10)


@skipUnless(connection.vendor == "postgresql", "reads PostgreSQL limits")
class ReadAvailableTests(TransactionTestCase):
    def url(self, database=None):
        db = connection.settings_dict
        return (
            f"postgresql://{db['USER']}:{db['PASSWORD']}@{db['HOST']}:"
            f"{db['PORT'] or 5432}/{database or db['NAME']}"
        )

    def test_other_clients_count_and_our_own_sessions_do_not(self):
        connection.close()
        before = budget_module.read_available(self.url())
        with psycopg.connect(self.url()):
            self.assertEqual(budget_module.read_available(self.url()), before)
        upper = self.url().replace("postgresql://", "POSTGRESQL://")
        self.assertEqual(budget_module.read_available(upper), before)
        # Another database on the same server is someone else.
        with psycopg.connect(self.url("postgres")):
            self.assertEqual(budget_module.read_available(self.url()), before - 1)

    def test_the_database_connection_limit_binds(self):
        name = connection.ops.quote_name(connection.settings_dict["NAME"])
        with connection.cursor() as cursor:
            cursor.execute(f"ALTER DATABASE {name} CONNECTION LIMIT 7")
        try:
            self.assertEqual(budget_module.read_available(self.url()), 7)
        finally:
            with connection.cursor() as cursor:
                cursor.execute(f"ALTER DATABASE {name} CONNECTION LIMIT -1")

    def test_reserved_connections_are_not_free(self):
        # A restart-only setting, so this session is told it is 7.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT coalesce(current_setting('reserved_connections', true), '0')"
            )
            real = int(cursor.fetchone()[0])
            cursor.execute("CREATE SCHEMA reserved_probe")
            self.addCleanup(self.drop_probe)
            cursor.execute(
                "CREATE FUNCTION reserved_probe.current_setting(text, boolean) "
                "RETURNS text LANGUAGE sql AS $$ SELECT '7' $$"
            )
        before = budget_module.read_available(self.url())
        told = self.url() + "?options=-csearch_path%3Dreserved_probe%2Cpg_catalog"
        self.assertEqual(budget_module.read_available(told), before + real - 7)

    def drop_probe(self):
        with connection.cursor() as cursor:
            cursor.execute("DROP SCHEMA reserved_probe CASCADE")
