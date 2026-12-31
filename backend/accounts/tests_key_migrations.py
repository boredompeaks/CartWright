"""The staff API key migrations can be rolled back with keys already issued."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag

from accounts.models import ApiKey
from accounts.tests_api_keys import make_key, staff_user
from orders.models import Refund

BEFORE_SCOPES = [("accounts", "0009_apikey")]


@tag("migrations")
class KeyMigrationTests(TransactionTestCase):
    def _migrate(self, targets):
        MigrationExecutor(connection).migrate(targets)

    def test_rolling_back_keeps_a_new_keys_longer_prefix(self):
        """Only PostgreSQL enforces the length, so only there can this fail."""
        key, _ = make_key(staff_user())
        leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
        try:
            self._migrate(BEFORE_SCOPES)
        finally:
            self._migrate(leaves)
        self.assertEqual(ApiKey.objects.get(pk=key.pk).prefix, key.prefix)

    def test_the_refunds_key_column_has_only_the_index_built_concurrently(self):
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(
                cursor, Refund._meta.db_table
            )
        indexes = [
            name
            for name, found in constraints.items()
            if found["index"] and found["columns"][0] == "api_key_id"
        ]
        self.assertEqual(indexes, ["orders_refund_api_key_idx"])
