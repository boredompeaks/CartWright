from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("products", "0024_products_restock_cycle"),
        ("accounts", "0005_wishlistitem"),
        ("cart", "0007_cartitem_variant_unique_lines"),
        ("orders", "0038_order_coupon_capped_at"),
    ]

    operations = [
        migrations.AlterModelTable(name="products", table="products_products"),
        migrations.RenameModel(old_name="products", new_name="Product"),
    ]
