"""#66 slice backfills: note-parsed FK (products 0021), audit-marker stamp
(orders 0035). Seeded at the pre-migration state, migrated to leaf, and
re-migrated backward/forward to prove the data steps reverse as no-ops.
"""

from decimal import Decimal

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag

from orders.models import Order as LiveOrder
from products.models import StockMovement as LiveMovement

ORDERS_BEFORE = [
    ("orders", "0034_refund_claim_token"),
    ("common", "0016_notificationintent_occurrence"),
]
PRODUCTS_BEFORE = [
    ("products", "0020_stockreservation_variant_unique"),
    ("orders", "0034_refund_claim_token"),
    ("common", "0016_notificationintent_occurrence"),
]


def _actors(apps):
    user_model = apps.get_model("auth", "User")
    user = user_model.objects.create(
        username="stringly-mig", email="stringly-mig@example.com", password="!"
    )
    order_model = apps.get_model("orders", "Order")
    order = order_model.objects.create(
        user=user,
        full_name="Mig Buyer",
        phone="9876543210",
        address="12 Rose Lane",
        city="Mumbai",
        state="Maharashtra",
        pincode="400001",
        total_amount=Decimal("900.00"),
        currency="INR",
    )
    return user, order


@tag("migrations")
class HeldStampBackfillTests(TransactionTestCase):
    def _migrate(self, targets):
        MigrationExecutor(connection).migrate(targets)

    def _leaves(self):
        return MigrationExecutor(connection).loader.graph.leaf_nodes()

    def test_earliest_marker_stamps_held_at_and_unmarked_stays_null(self):
        try:
            self._migrate(ORDERS_BEFORE)
            apps = (
                MigrationExecutor(connection).loader.project_state(ORDERS_BEFORE).apps
            )
            _user, order = _actors(apps)
            unmarked_model = apps.get_model("orders", "Order")
            unmarked = unmarked_model.objects.create(
                user_id=order.user_id,
                full_name="Mig Buyer",
                phone="9876543210",
                address="12 Rose Lane",
                city="Mumbai",
                state="Maharashtra",
                pincode="400001",
                total_amount=Decimal("900.00"),
                currency="INR",
            )
            audit_model = apps.get_model("common", "AuditEvent")
            for _ in range(2):
                audit_model.objects.create(
                    category="payment",
                    event_type="payment.stock_conflict",
                    order=order,
                    detail={"settlement": "held_for_refund"},
                )
            audit_model.objects.create(
                category="payment",
                event_type="payment.stock_conflict",
                order=unmarked,
                detail={"settlement": "something_else"},
            )
            expected_first = (
                audit_model.objects.filter(order=order)
                .order_by("created_at", "pk")
                .values_list("created_at", flat=True)
                .first()
            )
            order_id, unmarked_id = order.pk, unmarked.pk
        finally:
            self._migrate(self._leaves())

        self.assertEqual(
            LiveOrder.objects.get(pk=order_id).held_for_refund_at, expected_first
        )
        self.assertIsNone(LiveOrder.objects.get(pk=unmarked_id).held_for_refund_at)

        # Backward/forward: schema reverse drops the column, forward restamps.
        try:
            self._migrate(ORDERS_BEFORE)
        finally:
            self._migrate(self._leaves())
        self.assertEqual(
            LiveOrder.objects.get(pk=order_id).held_for_refund_at, expected_first
        )


@tag("migrations")
class StockMovementOrderBackfillTests(TransactionTestCase):
    def _migrate(self, targets):
        MigrationExecutor(connection).migrate(targets)

    def _leaves(self):
        return MigrationExecutor(connection).loader.graph.leaf_nodes()

    def test_sale_note_parses_to_fk_and_junk_stays_null(self):
        try:
            self._migrate(PRODUCTS_BEFORE)
            apps = (
                MigrationExecutor(connection).loader.project_state(PRODUCTS_BEFORE).apps
            )
            _user, order = _actors(apps)
            product_model = apps.get_model("products", "products")
            product = product_model.objects.create(
                name="Mig Rose",
                slug="mig-rose",
                description="Mig Rose description",
                price=Decimal("900.00"),
                size=50,
                stock=10,
                category="cartwright",
            )
            movement_model = apps.get_model("products", "StockMovement")

            def move(note, reason="sale"):
                return movement_model.objects.create(
                    product=product,
                    delta=-1,
                    reason=reason,
                    stock_after=9,
                    note=note,
                )

            matched = move(f"Order #{order.pk}")
            tampered = move("Order #1 restocked by hand")
            dangling = move("Order #999999")
            padded = move(f"Order #{order.pk:06d}")
            restock = move(f"Order #{order.pk}", reason="restock")
            ids = (
                matched.pk,
                tampered.pk,
                dangling.pk,
                padded.pk,
                restock.pk,
                order.pk,
            )
        finally:
            self._migrate(self._leaves())

        matched_id, tampered_id, dangling_id, padded_id, restock_id, order_id = ids
        self.assertEqual(LiveMovement.objects.get(pk=matched_id).order_id, order_id)
        self.assertIsNone(LiveMovement.objects.get(pk=tampered_id).order_id)
        self.assertIsNone(LiveMovement.objects.get(pk=dangling_id).order_id)
        self.assertIsNone(LiveMovement.objects.get(pk=padded_id).order_id)
        self.assertIsNone(LiveMovement.objects.get(pk=restock_id).order_id)

        try:
            self._migrate(PRODUCTS_BEFORE)
        finally:
            self._migrate(self._leaves())
        self.assertEqual(LiveMovement.objects.get(pk=matched_id).order_id, order_id)
