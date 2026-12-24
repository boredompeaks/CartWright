"""Connection budget: web and Celery sizes from database limits and the machine."""

from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

import psycopg
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase

from common import connection_budget as budget_module
from config.celery import size_worker_pool


def sizes(budget):
    return budget.web_workers, budget.web_threads, budget.celery_concurrency


class PlanTests(SimpleTestCase):
    def test_small_normal_and_huge(self):
        # (slots free, cores, MB) -> (web workers, threads, celery), per release
        cases = (
            ((22, 1, 1024), (1, 4, 2), 8),
            ((97, 2, 4096), (2, 4, 2), 44),
            ((97, 4, 8192), (4, 4, 4), 44),
            ((4997, 64, 262144), (16, 4, 8), 2249),
        )
        for args, expected, per_release in cases:
            with self.subTest(args=args):
                budget = budget_module.plan(*args, {})
                self.assertEqual(sizes(budget), expected)
                self.assertEqual(budget.per_release, per_release)
                self.assertTrue(budget.fits)

    def test_scarce_connections_shrink_celery_before_web(self):
        budget = budget_module.plan(15, 8, 16384, {})
        self.assertEqual(sizes(budget), (1, 4, 1))

    def test_memory_bounds_a_many_core_box(self):
        self.assertEqual(sizes(budget_module.plan(497, 32, 1024, {})), (2, 4, 3))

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
        self.assertEqual(sizes(budget), (2, 4, 2))
        self.assertIsNone(budget.available)
        self.assertNotIn("s3cret", "".join(logs.output))

    def test_budget_below_the_minimum_is_said_out_loud(self):
        with patch.object(budget_module, "read_available", return_value=6):
            with self.assertLogs(budget_module.logger, "ERROR") as logs:
                budget = budget_module.compute_budget({})
        self.assertEqual(sizes(budget), (1, 2, 1))
        self.assertIn("does not fit", logs.output[0])

    def test_celery_worker_takes_its_concurrency_from_the_budget(self):
        conf = SimpleNamespace(worker_concurrency=None)
        with patch.object(budget_module, "compute_budget") as compute:
            compute.return_value = budget_module.Budget(1, 4, 3)
            budget_module.current_budget.cache_clear()
            self.addCleanup(budget_module.current_budget.cache_clear)
            size_worker_pool(conf=conf)
        self.assertEqual(conf.worker_concurrency, 3)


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
