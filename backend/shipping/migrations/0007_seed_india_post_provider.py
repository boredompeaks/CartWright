"""Seed the India Post provider row, manual-only and OFF by default (F5).

India Post has no verified public self-serve API in this slice, so there is
deliberately no adapter, no credential setting and no boot check: this row
only makes the carrier selectable in admin (once staff activate it) like
the other admin-manual provider rows, and shipments filed under it take
the ordinary manual AWB/scan paths. The tracking template ships blank
rather than guessed -- no deep-link form could be verified against the
official site -- and staff fill in a validated https template in admin
when they enable the row; ``clean`` guards whatever they enter.

Forward is ``get_or_create`` on the code: a row an operator already made
by hand keeps its name/template/active state untouched. Reverse is a
no-op: ``get_or_create`` cannot record whether it inserted the row, so
deleting on downgrade could destroy an operator-created row's settings
(the code names the carrier, not who made the row). The seeded row is
inert while inactive, so leaving it is the safe downgrade (0005
precedent for non-invertible operations).
"""

from django.db import migrations

INDIA_POST_CODE = "india_post"
INDIA_POST_NAME = "India Post"


def seed_india_post_provider(apps, schema_editor):
    ShippingProvider = apps.get_model("shipping", "ShippingProvider")
    ShippingProvider.objects.get_or_create(
        code=INDIA_POST_CODE,
        defaults={
            "name": INDIA_POST_NAME,
            "tracking_url_template": "",
            "is_active": False,
        },
    )


def unseed_india_post_provider(apps, schema_editor):
    """Deliberate no-op: see the module docstring (provenance ambiguity)."""
    return None


class Migration(migrations.Migration):
    dependencies = [
        ("shipping", "0006_shipment_actual_cost_shipment_cod_amount_and_more"),
    ]

    operations = [
        migrations.RunPython(
            seed_india_post_provider,
            unseed_india_post_provider,
        ),
    ]
