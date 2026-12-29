"""Give every product ``image`` its primary gallery row.

Chunked, one transaction per chunk under the product row locks, and skips
products that already have a gallery, so an interrupted or repeated apply
converges. Old code writes ``image`` without a gallery row: pause catalogue
writes during a rolling deploy.

Reverse removes only rows still identical to what this wrote; the file stays
referenced by ``Product.image``.
"""

from django.db import migrations, transaction
from django.db.models import F

CHUNK = 500


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    Product = apps.get_model("products", "Product")
    ProductImage = apps.get_model("products", "ProductImage")
    with_image = Product.objects.using(alias).exclude(image="").exclude(image=None)
    last = 0
    while True:
        with transaction.atomic(using=alias):
            chunk = list(
                with_image.filter(pk__gt=last)
                .select_for_update(no_key=True)
                .order_by("pk")
                .values_list("pk", "image")[:CHUNK]
            )
            if not chunk:
                return
            filled = set(
                ProductImage.objects.using(alias)
                .filter(product_id__in=[pk for pk, _ in chunk])
                .values_list("product_id", flat=True)
            )
            ProductImage.objects.using(alias).bulk_create(
                ProductImage(product_id=pk, image=image, is_primary=True)
                for pk, image in chunk
                if pk not in filled
            )
        last = chunk[-1][0]


def remove_backfilled(apps, schema_editor):
    ProductImage = apps.get_model("products", "ProductImage")
    ProductImage.objects.using(schema_editor.connection.alias).filter(
        image=F("product__image"), alt_text="", position=0, is_primary=True
    ).delete()


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("products", "0030_productvariant_image_productimage")]

    operations = [migrations.RunPython(backfill, remove_backfilled)]
