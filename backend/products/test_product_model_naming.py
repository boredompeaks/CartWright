from django.apps import apps
from django.test import SimpleTestCase, tag

from products.models import Product


@tag("products")
class ProductModelNamingTests(SimpleTestCase):
    def test_class_name_is_capwords_product(self):
        self.assertEqual(Product.__name__, "Product")

    def test_model_name_and_label_lower_are_products_product(self):
        self.assertEqual(Product._meta.app_label, "products")
        self.assertEqual(Product._meta.model_name, "product")
        self.assertEqual(Product._meta.label_lower, "products.product")
        self.assertIs(apps.get_model("products", "product"), Product)

    def test_physical_table_stays_products_products(self):
        self.assertEqual(Product._meta.db_table, "products_products")

    def test_default_plural_is_products_not_productss(self):
        self.assertEqual(Product._meta.verbose_name, "product")
        self.assertEqual(Product._meta.verbose_name_plural, "products")
