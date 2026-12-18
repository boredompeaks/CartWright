"""Hot-path indexes, built without blocking writes.

``CREATE INDEX CONCURRENTLY`` cannot run inside a transaction, so this
migration is non-atomic and each index builds under ``SHARE UPDATE
EXCLUSIVE`` instead of ``SHARE``: webhook/capture writes keep flowing while it
runs. The lock-order deadlock with the webhook writer is therefore gone.

A retry is resumable. A non-atomic migration commits each completed operation
but records the migration only after all of them, so an interrupted run re-runs
every operation. An interrupted ``CREATE INDEX CONCURRENTLY`` leaves its index
behind and that index can be INVALID (a failed validation), so each operation
reads ``pg_index`` first: an already-VALID index is skipped, an INVALID one is
dropped concurrently and rebuilt. The build itself is ``IF NOT EXISTS`` as a
last guard, and the reverse drops each index concurrently with ``IF EXISTS``.
"""

from django.conf import settings
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models
from django.db.migrations.operations.models import AddIndex


class AddIndexConcurrentlyOrPlain(AddIndexConcurrently):
    """CONCURRENTLY on PostgreSQL; an ordinary build on other backends.

    On PostgreSQL the forward build is resumable: an index left by an
    interrupted concurrent build is skipped when VALID and dropped and
    rebuilt when INVALID.
    """

    def _index_validity(self, connection, name):
        """True for a valid index, False for INVALID, None when absent."""
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT i.indisvalid FROM pg_index i "
                "WHERE i.indexrelid = to_regclass(%s)",
                [name],
            )
            row = cursor.fetchone()
        return None if row is None else row[0]

    def _resume(self, schema_editor):
        """Return True when the index is already valid and needs no build."""
        validity = self._index_validity(schema_editor.connection, self.index.name)
        if validity:
            return True
        if validity is False:
            # A concurrent build that died leaves the index INVALID; it must
            # go before the rebuild can take its name.
            schema_editor.execute(
                schema_editor.sql_delete_index_concurrently
                % {"name": schema_editor.quote_name(self.index.name)}
            )
        return False

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            return AddIndex.database_forwards(
                self, app_label, schema_editor, from_state, to_state
            )
        self._ensure_not_in_transaction(schema_editor)
        model = to_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        if self._resume(schema_editor):
            return
        # Django's concurrent template has no IF NOT EXISTS; keep the create
        # idempotent against anything that reappears between check and build.
        create_sql = schema_editor.sql_create_index_concurrently.replace(
            "CREATE INDEX CONCURRENTLY", "CREATE INDEX CONCURRENTLY IF NOT EXISTS", 1
        )
        schema_editor.execute(
            self.index.create_sql(
                model, schema_editor, concurrently=True, sql=create_sql
            ),
            params=None,
        )

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            return AddIndex.database_backwards(
                self, app_label, schema_editor, from_state, to_state
            )
        return super().database_backwards(
            app_label, schema_editor, from_state, to_state
        )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("orders", "0038_order_coupon_capped_at"),
        ("shipping", "0007_seed_india_post_provider"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        AddIndexConcurrentlyOrPlain(
            model_name="order",
            index=models.Index(
                fields=["-created_at", "-id"], name="orders_created_id_desc_idx"
            ),
        ),
        AddIndexConcurrentlyOrPlain(
            model_name="paymentevent",
            index=models.Index(
                fields=["event_type", "outcome", "id"], name="orders_pe_replay_idx"
            ),
        ),
        AddIndexConcurrentlyOrPlain(
            model_name="paymentevent",
            index=models.Index(
                fields=["gateway_payment_id", "outcome", "event_type"],
                name="orders_pe_gateway_idx",
            ),
        ),
    ]
