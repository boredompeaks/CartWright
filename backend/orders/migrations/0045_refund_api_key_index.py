"""The index behind a key's 24-hour refund total, built without blocking writes."""

from importlib import import_module

from django.db import migrations, models

AddIndex = import_module(
    "orders.migrations.0039_hot_path_indexes"
).AddIndexConcurrentlyOrPlain


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("orders", "0044_refund_api_key"),
    ]

    operations = [
        AddIndex(
            model_name="refund",
            index=models.Index(
                fields=["api_key", "updated_at"], name="orders_refund_api_key_idx"
            ),
        ),
    ]
