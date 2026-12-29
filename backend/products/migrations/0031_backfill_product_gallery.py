"""Give every product ``image`` its primary gallery row.

Chunked, one transaction per chunk under the product row locks, and skips
products that already have a gallery, so an interrupted or repeated apply
converges. Old code writes ``image`` without a gallery row: pause catalogue
writes during a rolling deploy.

Reverse keeps the rows, which cannot be told apart from ones staff made;
reversing 0030 drops the table.
"""

from django.db import migrations, transaction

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


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("products", "0030_productvariant_image_productimage")]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
