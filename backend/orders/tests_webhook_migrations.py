"""#113/#147: single orders leaf; 0029 backfills dedup_key from stored payload."""

from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import TransactionTestCase, tag

from orders.models import PaymentEvent
from orders.webhooks import _dedup_key

BEFORE_BACKFILL = [("orders", "0028_paymentevent_dedup_key")]
PAYLOAD = {
    "event": "payment.captured",
    "payload": {
        "payment": {
            "entity": {
                "id": "pay_OLD1",
                "order_id": "order_OLD1",
                "amount": 5000,
                "currency": "INR",
            }
        }
    },
}


@tag("migrations")
class PaymentEventDedupBackfillTests(TransactionTestCase):
    def _migrate(self, targets):
        MigrationExecutor(connection).migrate(targets)

    def _leaves(self):
        return MigrationExecutor(connection).loader.graph.leaf_nodes()

    def test_orders_has_a_single_leaf_at_0039(self):
        # The single-leaf invariant survives 0030 (GuestClaimCode, #82), 0031
        # (mint sentinel, PR178), 0032 (return lines/stamps, #106), 0033
        # (authorized vocab removal, #66 C3), 0034 (refund claim token,
        # PR193), 0035 (held stamp, #66 slice), 0036 (COD payment states,
        # F3), 0037 (refund attempt evidence, #233), 0038 (COD coupon
        # capped stamp, #236) and 0039 (hot-path indexes, #360)
        # and 0040 (tax snapshot columns), each
        # chaining off the previous leaf.
        graph = MigrationLoader(connection).graph
        self.assertIn(("orders", "0028_paymentevent_dedup_key"), graph.nodes)
        self.assertIn(("orders", "0029_backfill_paymentevent_dedup_key"), graph.nodes)
        self.assertIn(("orders", "0030_guest_claim_code"), graph.nodes)
        self.assertIn(("orders", "0031_order_payment_mint_sentinel"), graph.nodes)
        self.assertIn(("orders", "0032_return_lines_timestamps"), graph.nodes)
        self.assertIn(("orders", "0033_remove_authorized_payment_status"), graph.nodes)
        self.assertIn(("orders", "0034_refund_claim_token"), graph.nodes)
        self.assertIn(("orders", "0035_held_for_refund_at"), graph.nodes)
        self.assertIn(("orders", "0036_cod_payment_states"), graph.nodes)
        self.assertIn(("orders", "0037_refund_attempt_evidence"), graph.nodes)
        self.assertIn(("orders", "0038_order_coupon_capped_at"), graph.nodes)
        self.assertIn(
            ("orders", "0040_order_tax_amount_order_tax_inclusive_and_more"),
            graph.nodes,
        )
        self.assertIn(("orders", "0041_payment_event_capture_indexes"), graph.nodes)
        self.assertIn(("orders", "0042_invoice"), graph.nodes)
        self.assertIn(("orders", "0043_creditnote"), graph.nodes)
        self.assertIn(("orders", "0044_refund_api_key"), graph.nodes)
        self.assertIn(("orders", "0045_refund_api_key_index"), graph.nodes)
        orders_leaves = [node for node in graph.leaf_nodes() if node[0] == "orders"]
        self.assertEqual(
            orders_leaves,
            [("orders", "0045_refund_api_key_index")],
        )

    def test_backfill_keys_pre113_rows_so_redelivery_dedups(self):
        graph = MigrationLoader(connection).graph
        self.assertIn(("orders", "0029_backfill_paymentevent_dedup_key"), graph.nodes)
        try:
            self._migrate(BEFORE_BACKFILL)
            apps = (
                MigrationExecutor(connection).loader.project_state(BEFORE_BACKFILL).apps
            )
            HistoricalEvent = apps.get_model("orders", "PaymentEvent")
            first = HistoricalEvent.objects.create(
                event_id="evt_OLD1", event_type="payment.captured", payload=PAYLOAD
            )
            HistoricalEvent.objects.create(
                event_id="evt_OLD2", event_type="payment.captured", payload=PAYLOAD
            )
            HistoricalEvent.objects.create(
                event_id="evt_OLD3",
                event_type="payment.captured",
                payload=["not", "a", "dict"],
            )
        finally:
            self._migrate(self._leaves())

        # Backward then forward again: the data migration reverses cleanly.
        try:
            self._migrate(BEFORE_BACKFILL)
        finally:
            self._migrate(self._leaves())

        first.refresh_from_db()
        self.assertEqual(first.dedup_key, _dedup_key(PAYLOAD))
        # The duplicate delivery and the unhashable payload stay NULL.
        self.assertIsNone(PaymentEvent.objects.get(event_id="evt_OLD2").dedup_key)
        self.assertIsNone(PaymentEvent.objects.get(event_id="evt_OLD3").dedup_key)
        # A fresh-id redelivery computes the backfilled key and collides.
        with self.assertRaises(IntegrityError), transaction.atomic():
            PaymentEvent.objects.create(
                event_id="evt_FRESH1",
                dedup_key=_dedup_key(PAYLOAD),
                event_type="payment.captured",
                payload=PAYLOAD,
            )
        self.assertEqual(PaymentEvent.objects.count(), 3)
