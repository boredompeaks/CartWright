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
by hand keeps its name/template/active state untouched. Reverse deletes
the seeded row only while no parcel points at it (the FK is PROTECT, and
a linked parcel's tracking link must never be migration-deleted); a
linked row is left in place, documented rather than implied.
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
    ShippingProvider = apps.get_model("shipping", "ShippingProvider")
    Shipment = apps.get_model("shipping", "Shipment")
    seeded = ShippingProvider.objects.filter(code=INDIA_POST_CODE).first()
    if (
        seeded is not None
        and not Shipment.objects.filter(provider_id=seeded.pk).exists()
    ):
        seeded.delete()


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
