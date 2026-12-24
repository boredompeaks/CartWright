"""0039_hot_path_indexes resumes an interrupted concurrent build.

A non-atomic migration commits each completed operation but records the
migration only after all of them, so a retry re-runs every operation. An
interrupted ``CREATE INDEX CONCURRENTLY`` leaves its index behind and that
index can be INVALID, so the retry must skip a finished index, rebuild an
invalid one, and still reverse cleanly.
"""

import unittest

from django.db import DatabaseError, connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag

from orders.models import Order, PaymentEvent

PG_ONLY = unittest.skipUnless(
    connection.vendor == "postgresql",
    "concurrent index build proof (PostgreSQL only)",
)

MIGRATION = ("orders", "0039_hot_path_indexes")
PREVIOUS = ("orders", "0038_order_coupon_capped_at")
INDEX_NAMES = (
    "orders_created_id_desc_idx",
    "orders_pe_replay_idx",
    "orders_pe_gateway_idx",
)


@tag("orders")
@PG_ONLY
class HotPathIndexResumeTests(TransactionTestCase):
    def _migrate(self, target):
        MigrationExecutor(connection).migrate([target])

    def _index_validity(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT c.relname, i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = ANY(%s)",
                [list(INDEX_NAMES)],
            )
            return dict(cursor.fetchall())

    def _drop_leftovers(self):
        with connection.cursor() as cursor:
            for name in INDEX_NAMES:
                cursor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")

    def test_interrupted_concurrent_build_is_resumed(self):
        self._migrate(PREVIOUS)
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"CREATE INDEX orders_created_id_desc_idx ON "
                    f"{Order._meta.db_table} "
                    f"({Order._meta.get_field('created_at').column} DESC, id DESC)"
                )
            PaymentEvent.objects.bulk_create(
                [
                    PaymentEvent(
                        event_id=f"evt_resume_{n}",
                        dedup_key=f"dedup_resume_{n}",
                        event_type="payment.captured",
                        gateway_payment_id="pay_resume",
                        payload={},
                        outcome=PaymentEvent.Outcome.APPLIED,
                    )
                    for n in range(2)
                ]
            )
            # A build that dies at validation leaves the index INVALID; the
            # duplicate-key failure is deterministic and leaves the same state.
            with self.assertRaises(DatabaseError):
                with connection.cursor() as cursor:
                    cursor.execute(
                        "CREATE UNIQUE INDEX CONCURRENTLY orders_pe_replay_idx "
                        f"ON {PaymentEvent._meta.db_table} ((1))"
                    )
            self.assertEqual(self._index_validity().get("orders_pe_replay_idx"), False)

            try:
                self._migrate(MIGRATION)
            except DatabaseError as exc:
                self.fail(f"retry after an interrupted build failed: {exc}")
            self.assertEqual(self._index_validity(), dict.fromkeys(INDEX_NAMES, True))

            self._migrate(PREVIOUS)
            self.assertEqual(self._index_validity(), {})

            self._migrate(MIGRATION)
            self.assertEqual(self._index_validity(), dict.fromkeys(INDEX_NAMES, True))
        finally:
            # Leave the shared test database at the leaf whatever happened.
            self._drop_leftovers()
            self._migrate(PREVIOUS)
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes("orders"))
