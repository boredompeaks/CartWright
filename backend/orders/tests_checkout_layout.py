"""The checkout move keeps the view module's public names, and the domain
package never reaches back into the views."""

import ast
from pathlib import Path

from django.test import SimpleTestCase

from orders.checkout import coupons, inputs, pricing, replay, writer
from orders.views import checkout as checkout_views

PACKAGE = Path(__file__).resolve().parent / "checkout"


class CheckoutLayoutTests(SimpleTestCase):
    def test_public_names_are_the_domain_objects(self):
        homes = (coupons, inputs, pricing, replay, writer)
        for name in checkout_views.__all__:
            for home in homes:
                if hasattr(home, name):
                    with self.subTest(name=name):
                        self.assertIs(
                            getattr(checkout_views, name), getattr(home, name)
                        )

    def test_the_domain_package_imports_no_view(self):
        for path in PACKAGE.glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom):
                    with self.subTest(module=path.name, line=node.lineno):
                        self.assertNotIn("views", (node.module or "").split("."))
