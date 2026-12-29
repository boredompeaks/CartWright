# Variant authority cutover — schema.
#
# ProductVariant.image (ImageField) becomes legacy_image in model state only:
# the column stays ``image`` so old code works during rollout and rollback. A new ProductVariant.image ForeignKey points at the
# product's ProductImage pool (nullable, SET_NULL). Product.price / Product.size
# get inert defaults so the product write surface can stop accepting legacy
# columns while the columns stay in the database for the money-path fallbacks
# (never dropped here).
#
# The data backfill lives in 0032_variant_authority_data: keeping DDL and the
# data writes in separate migrations lets PostgreSQL create the new FK's index
# before any row triggers are pending (a single atomic migration fails with
# "cannot CREATE INDEX ... pending trigger events").

from decimal import Decimal

import django.db.models.deletion
from django.db import migrations, models

import products.models


class Migration(migrations.Migration):
    dependencies = [
        ("products", "0030_productvariant_image_productimage"),
    ]

    operations = [
        migrations.AlterField(
            model_name="product",
            name="price",
            field=models.DecimalField(
                decimal_places=2, default=Decimal("0.00"), max_digits=10
            ),
        ),
        migrations.AlterField(
            model_name="product",
            name="size",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RenameField(
                    model_name="productvariant",
                    old_name="image",
                    new_name="legacy_image",
                ),
                migrations.AlterField(
                    model_name="productvariant",
                    name="legacy_image",
                    field=models.ImageField(
                        blank=True,
                        db_column="image",
                        null=True,
                        upload_to="products/variants/",
                        validators=[products.models.validate_image_size],
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="productvariant",
            name="image",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="variants",
                to="products.productimage",
            ),
        ),
    ]
