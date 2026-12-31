from django.core.management.base import BaseCommand
from django.db import DEFAULT_DB_ALIAS

from products import variant_backfill
from products.catalogue import invalidate_catalogue
from products.models import Product, ProductImage, ProductVariant


class Command(BaseCommand):
    help = (
        "Repair products written by pre-variant code after the variant "
        "migrations ran. Idempotent."
    )

    def handle(self, *args, **options):
        alias = DEFAULT_DB_ALIAS
        variant_backfill.pool_variant_images(
            ProductVariant, Product, ProductImage, alias=alias, relink=False
        )
        variant_backfill.create_default_variants(ProductVariant, Product, alias=alias)
        variant_backfill.adopt_product_images(Product, alias=alias)
        variant_backfill.refresh_aggregates(ProductVariant, Product, alias=alias)
        invalidate_catalogue()
        self.stdout.write("variant backfill complete")
