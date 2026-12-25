"""Indexes for captures waiting on their order, built without blocking writes."""

from importlib import import_module

import django.db.models.fields.json
from django.db import migrations, models

AddIndex = import_module(
    "orders.migrations.0039_hot_path_indexes"
).AddIndexConcurrentlyOrPlain


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("orders", "0040_order_tax_amount_order_tax_inclusive_and_more"),
    ]

    operations = [
        AddIndex(
            model_name="paymentevent",
            index=models.Index(
                django.db.models.fields.json.KeyTextTransform(
                    "order_id",
                    django.db.models.fields.json.KeyTextTransform(
                        "entity",
                        django.db.models.fields.json.KeyTextTransform(
                            "payment",
                            django.db.models.fields.json.KeyTextTransform(
                                "payload", "payload"
                            ),
                        ),
                    ),
                ),
                condition=models.Q(
                    ("event_type", "payment.captured"),
                    ("order__isnull", True),
                    ("outcome", "recorded"),
                ),
                name="orders_pe_waiting_idx",
            ),
        ),
        AddIndex(
            model_name="paymentevent",
            index=models.Index(
                condition=models.Q(
                    ("event_type", "payment.captured"),
                    ("order__isnull", False),
                    ("outcome", "recorded"),
                ),
                fields=["id"],
                name="orders_pe_queued_idx",
            ),
        ),
    ]
