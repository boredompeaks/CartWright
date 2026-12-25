"""Hot-path index pins: the admin order book and the PaymentEvent replay /
recorded-refund lookups must plan through their composite index instead of a
sequential scan.

The assertions are EXPLAIN shape, not query counts: an empty table would pass
assertNumQueries with or without the index. Rows are seeded and ANALYZEd inside
the test transaction so the planner has real statistics, then rolled back.
"""

import unittest

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, tag

from common.testing import ApiTestCase
from orders.models import Order, PaymentEvent
from orders.replay import recorded_capture_events, recorded_refund_events
from orders.state import WEBHOOK_EVENT_CAPTURED, WEBHOOK_REFUND_EVENTS

PG_ONLY = unittest.skipUnless(
    connection.vendor == "postgresql", "EXPLAIN index proof (PostgreSQL only)"
)

SEED_ROWS = 5000


def _assert_index_plan(test, plan, table, index):
    test.assertIn(index, plan, plan)
    test.assertNotIn(f"Seq Scan on {table}", plan, plan)


class HotPathIndexMigrationShapeTests(SimpleTestCase):
    """The live tables are indexed under concurrent builds, never a blocking
    ``AddIndex`` inside one transaction (release applies migrations while the
    old backend still serves writes)."""

    def test_hot_path_indexes_build_concurrently(self):
        migration = MigrationLoader(None).get_migration(
            "orders", "0039_hot_path_indexes"
        )
        self.assertFalse(migration.atomic)
        self.assertEqual(len(migration.operations), 3)
        for operation in migration.operations:
            self.assertIsInstance(operation, AddIndexConcurrently)


@tag("orders")
@PG_ONLY
class HotPathIndexPlanTests(ApiTestCase):
    def _analyze(self, *tables):
        with connection.cursor() as cursor:
            for table in tables:
                cursor.execute(f"ANALYZE {table}")

    def _seed_orders(self):
        user = self.make_user("hot-index")
        Order.objects.bulk_create(
            [
                Order(
                    user=user,
                    status="confirmed",
                    total_amount="100.00",
                    full_name=f"Index Seeder {n}",
                    phone="9000000000",
                    address="1 Hot Path",
                    city="Bengaluru",
                    state="Karnataka",
                    pincode="560001",
                    discount_amount="0.00",
                    currency="INR",
                    fulfilment_status="unfulfilled",
                    payment_status="pending",
                    payment_method="prepaid",
                    guest_email="",
                    shipping_amount="0.00",
                    shipping_method_code="standard",
                )
                for n in range(SEED_ROWS)
            ],
            batch_size=500,
        )
        self._analyze(Order._meta.db_table)

    def _seed_payment_events(self):
        rows = []
        for n in range(SEED_ROWS):
            # recorded is the exception (a maintenance/outage backlog), most
            # deliveries are applied or refused.
            if n % 50 == 0:
                event_type, outcome, gateway = "payment.refunded", "recorded", "pay_hot"
            elif n % 25 == 0:
                event_type, outcome = "payment.captured", "recorded"
                gateway = "pay_hot" if n % 75 == 0 else f"pay_{n}"
            elif n % 10 == 0:
                event_type, outcome, gateway = "refund.processed", "applied", f"pay_{n}"
            else:
                event_type, outcome, gateway = "payment.captured", "applied", f"pay_{n}"
            rows.append(
                PaymentEvent(
                    event_id=f"evt_hot_{n}",
                    dedup_key=f"dedup_hot_{n}",
                    event_type=event_type,
                    gateway_payment_id=gateway,
                    payload={},
                    outcome=outcome,
                )
            )
        PaymentEvent.objects.bulk_create(rows, batch_size=500)
        # auto_now_add pins every row to "now"; age them so a created_at range
        # predicate has something to match (the alert reads an hour-old backlog).
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE {PaymentEvent._meta.db_table} "
                "SET created_at = now() - interval '2 days'"
            )
        self._analyze(PaymentEvent._meta.db_table)

    def test_admin_order_list_pages_through_created_id_index(self):
        self._seed_orders()
        plan = (
            Order.objects.select_related("coupon")
            .order_by("-created_at", "-id")[:20]
            .explain()
        )
        _assert_index_plan(
            self, plan, Order._meta.db_table, "orders_created_id_desc_idx"
        )

    def test_replay_queues_use_event_type_outcome_index(self):
        self._seed_payment_events()
        for queryset, index in (
            # Unlinked captures (the seed's) are not in the capture queue's index.
            (recorded_capture_events(), "orders_pe_queued_idx"),
            (recorded_refund_events(), "orders_pe_replay_idx"),
        ):
            with self.subTest(queryset=str(queryset.query)):
                _assert_index_plan(
                    self, queryset.explain(), PaymentEvent._meta.db_table, index
                )

    def test_recorded_refund_lookup_uses_gateway_index(self):
        self._seed_payment_events()
        plan = (
            PaymentEvent.objects.filter(
                event_type__in=WEBHOOK_REFUND_EVENTS,
                gateway_payment_id="pay_hot",
                outcome=PaymentEvent.Outcome.RECORDED,
            )
            .order_by("id")
            .explain()
        )
        _assert_index_plan(
            self, plan, PaymentEvent._meta.db_table, "orders_pe_gateway_idx"
        )

    def test_backlog_alert_reads_the_same_replay_prefix(self):
        from datetime import timedelta

        from django.utils import timezone

        self._seed_payment_events()
        plan = (
            PaymentEvent.objects.filter(
                event_type=WEBHOOK_EVENT_CAPTURED,
                outcome=PaymentEvent.Outcome.RECORDED,
                order__isnull=False,
                created_at__lt=timezone.now() - timedelta(hours=1),
            )
            .order_by("created_at", "id")
            .explain()
        )
        _assert_index_plan(
            self, plan, PaymentEvent._meta.db_table, "orders_pe_queued_idx"
        )
