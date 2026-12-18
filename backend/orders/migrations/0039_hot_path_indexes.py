"""Hot-path indexes, built without blocking writes.

``CREATE INDEX CONCURRENTLY`` cannot run inside a transaction, so this
migration is non-atomic and each index builds under ``SHARE UPDATE
EXCLUSIVE`` instead of ``SHARE``: webhook/capture writes keep flowing while it
runs. The lock-order deadlock with the webhook writer is therefore gone.

An interrupted run is retried from the top: a non-atomic migration commits
each completed operation but records the migration only after all of them, so
a retry re-runs every ``CREATE INDEX CONCURRENTLY`` and fails with "relation
already exists" if any index survived. Recovery (preferred): drop all three
indexes concurrently - each ``DROP INDEX CONCURRENTLY IF EXISTS <name>`` in its
own transaction - and re-run; they are new and unused by the serving code, and
the concurrent rebuild never blocks writes. Alternative when rebuild time
matters: create only the missing index manually with the exact definition and
``migrate --fake`` after verifying all three exist; not preferred because a
wrong definition or an unverified fake records the migration without the
index.
"""

from django.conf import settings
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models
from django.db.migrations.operations.models import AddIndex


class AddIndexConcurrentlyOrPlain(AddIndexConcurrently):
    """CONCURRENTLY on PostgreSQL; an ordinary build on other backends."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            return AddIndex.database_forwards(
                self, app_label, schema_editor, from_state, to_state
            )
        return super().database_forwards(app_label, schema_editor, from_state, to_state)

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
