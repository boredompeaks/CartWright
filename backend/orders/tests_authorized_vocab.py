"""C3 pins: internal payment vocab has no ``authorized`` state (#66 slice).

Provider ``authorized``/``payment.authorized`` is Razorpay vocab, not the
internal payment_status: a fetched provider-authorized payment is refused
as not-captured, leaving the order on internal ``pending``.
"""

from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, tag

from orders import state
from orders.models import Order
from orders.provider import (
    ACCEPTED_PAYMENT_STATUSES,
    TERMINAL_PAYMENT_STATUSES,
    PaymentRecord,
    ProviderMismatch,
    validate_payment,
)


@tag("orders")
class AuthorizedVocabRemovalTests(SimpleTestCase):
    EXPECTED_CHOICES = [
        ("pending", "Pending"),
        ("captured", "Captured"),
        ("failed", "Failed"),
        ("partially_refunded", "Partially refunded"),
        ("refunded", "Refunded"),
        ("cod_pending", "Cash on delivery pending"),
        ("cod_collected", "Cash on delivery collected"),
        ("cod_refused", "Cash on delivery refused"),
    ]
    EXPECTED_TRANSITIONS = {
        "pending": {"captured", "failed"},
        "captured": {"partially_refunded", "refunded"},
        "partially_refunded": {"refunded"},
        "failed": {"captured"},
        "refunded": set(),
        "cod_pending": {"cod_collected", "cod_refused"},
        "cod_collected": set(),
        "cod_refused": set(),
    }

    def test_payment_status_choices_exclude_authorized_literal(self):
        self.assertEqual(state.PAYMENT_STATUS_CHOICES, self.EXPECTED_CHOICES)
        self.assertNotIn("authorized", {v for v, _ in state.PAYMENT_STATUS_CHOICES})

    def test_order_field_choices_are_the_state_constant(self):
        # models.py passes PAYMENT_STATUS_CHOICES itself (single truth);
        # Django copies the list onto the field, so equality is the pin.
        field = Order._meta.get_field("payment_status")
        self.assertEqual(field.choices, self.EXPECTED_CHOICES)

    def test_payment_transition_table_excludes_authorized_literal(self):
        self.assertEqual(state.PAYMENT_ALLOWED_TRANSITIONS, self.EXPECTED_TRANSITIONS)
        self.assertNotIn("authorized", state.PAYMENT_ALLOWED_TRANSITIONS)
        for targets in state.PAYMENT_ALLOWED_TRANSITIONS.values():
            self.assertNotIn("authorized", targets)
        self.assertFalse(state.payment_transition_allowed("authorized", "captured"))
        self.assertFalse(state.payment_transition_allowed("pending", "authorized"))

    def test_derivations_recompute_without_authorized(self):
        self.assertEqual(
            state.CAPTURED_MONEY_PAYMENT_STATUSES,
            frozenset({"captured", "partially_refunded"}),
        )
        self.assertEqual(
            state.CAPTURED_SALE_PAYMENT_STATUSES,
            frozenset({"captured", "partially_refunded", "refunded"}),
        )

    def test_provider_authorized_fetch_is_refused_not_internal_authorized(self):
        self.assertEqual(ACCEPTED_PAYMENT_STATUSES, frozenset({"captured"}))
        self.assertNotIn("authorized", TERMINAL_PAYMENT_STATUSES)
        record = PaymentRecord(
            id="pay_AUTH1",
            gateway_order_id="order_1",
            amount_minor=100,
            currency="INR",
            status="authorized",
            raw={"status": "authorized"},
        )
        with self.assertRaises(ProviderMismatch) as ctx:
            validate_payment(
                record,
                claimed_payment_id="pay_AUTH1",
                expected_order_id="order_1",
                expected_minor_units=100,
                expected_currency="INR",
            )
        self.assertEqual(ctx.exception.reason, "status_not_captured")
        self.assertFalse(ctx.exception.terminal)

    def test_provider_webhook_event_vocab_is_kept(self):
        self.assertEqual(state.WEBHOOK_EVENT_AUTHORIZED, "payment.authorized")

    def test_orders_migration_graph_has_single_leaf_0039(self):
        loader = MigrationLoader(None)
        leaves = loader.graph.leaf_nodes()
        orders_leaves = [node for node in leaves if node[0] == "orders"]
        self.assertEqual(
            orders_leaves,
            [("orders", "0040_order_tax_amount_order_tax_inclusive_and_more")],
        )
