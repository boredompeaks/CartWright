from types import SimpleNamespace

from django.contrib.auth.models import Group, User
from django.test import SimpleTestCase, TestCase, tag

from backoffice.nav import NAV_GROUPS, regroup_app_list
from common.roles import ROLE_SUPPORT
from products.models import Product

TEST_PASSWORD = "S3cure-Passphrase!"


def make_role_user(role, username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=TEST_PASSWORD,
        is_staff=True,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def models_in(app_list, slug):
    return [
        model["name"]
        for app in app_list
        if app["app_label"] == slug
        for model in app["models"]
    ]


def all_model_names(app_list):
    return {model["name"] for app in app_list for model in app["models"]}


def model_dict(model, name=None, object_name=None):
    return {
        "model": model,
        "name": name or str(model._meta.verbose_name_plural),
        "object_name": object_name or getattr(model._meta, "object_name", ""),
        "perms": {"view": True},
        "admin_url": None,
        "add_url": None,
    }


def app_entry(label, models):
    return {
        "name": label,
        "app_label": label,
        "app_url": f"/admin/{label}/",
        "has_module_perms": True,
        "models": models,
    }


@tag("e2e")
class CuratedNavIndexTests(TestCase):
    def test_superuser_index_shows_curated_groups_in_order(self):
        root = User.objects.create_superuser(
            "nav-root", "nav-root@example.com", TEST_PASSWORD
        )
        self.client.force_login(root)
        res = self.client.get("/admin/")
        self.assertEqual(res.status_code, 200)
        app_list = res.context["app_list"]
        self.assertEqual(
            [app["name"] for app in app_list],
            [label for _, label, _ in NAV_GROUPS],
        )
        for _, label, _ in NAV_GROUPS:
            self.assertContains(res, label)
        self.assertIn("Blacklisted Tokens", models_in(app_list, "advanced"))
        for slug in ("orders", "products", "customers", "shipping", "settings"):
            self.assertNotIn("Blacklisted Tokens", models_in(app_list, slug))
            self.assertNotIn("Order status events", models_in(app_list, slug))
        self.assertIn("Order status events", models_in(app_list, "advanced"))

    def test_admin_finds_invoice_settings_under_settings(self):
        root = User.objects.create_superuser(
            "nav-invoice", "nav-invoice@example.com", TEST_PASSWORD
        )
        self.client.force_login(root)
        app_list = self.client.get("/admin/").context["app_list"]
        self.assertIn("Invoice settings", models_in(app_list, "settings"))
        self.assertNotIn("Invoice settings", models_in(app_list, "advanced"))

    def test_restricted_support_staff_sees_only_models_they_can_view(self):
        self.client.force_login(make_role_user(ROLE_SUPPORT, "nav-support"))
        res = self.client.get("/admin/")
        self.assertEqual(res.status_code, 200)
        app_list = res.context["app_list"]
        self.assertEqual(
            [app["name"] for app in app_list],
            ["Orders", "Products", "Customers", "Shipping", "Advanced / System"],
        )
        names = all_model_names(app_list)
        self.assertIn("Orders", names)
        self.assertIn("Products", names)
        self.assertIn("Users", names)
        for hidden in (
            "Blacklisted Tokens",
            "Outstanding Tokens",
            "Site settings",
            "Groups",
            "Coupons",
            "Refunds",
            "Shipping methods",
        ):
            with self.subTest(model=hidden):
                self.assertNotIn(hidden, names)
        self.assertEqual(models_in(app_list, "settings"), [])


class RegroupAppListTests(SimpleTestCase):
    def test_unmapped_model_lands_in_advanced(self):
        mystery = SimpleNamespace(
            _meta=SimpleNamespace(app_label="mystery", model_name="thing")
        )
        unmapped = model_dict(mystery, name="Mystery things")
        product = model_dict(Product, name="Products")
        app_list = [
            app_entry("unmapped", [unmapped]),
            app_entry("products", [product]),
        ]
        groups = regroup_app_list(app_list)
        self.assertEqual([g["app_label"] for g in groups], ["products", "advanced"])
        self.assertEqual(groups[0]["models"], [product])
        self.assertEqual(groups[1]["models"], [unmapped])
        self.assertIs(groups[1]["models"][0], unmapped)

    def test_group_order_follows_nav_groups_not_app_list_order(self):
        mystery = SimpleNamespace(
            _meta=SimpleNamespace(app_label="mystery", model_name="thing")
        )
        unmapped = model_dict(mystery, name="Mystery things")
        product = model_dict(Product, name="Products")
        app_list = [
            app_entry("unmapped", [unmapped]),
            app_entry("products", [product]),
        ]
        groups = regroup_app_list(app_list)
        order = [slug for slug, _, _ in NAV_GROUPS]
        self.assertEqual(
            [order.index(g["app_label"]) for g in groups],
            sorted(order.index(g["app_label"]) for g in groups),
        )
        self.assertEqual([g["name"] for g in groups], ["Products", "Advanced / System"])

    def test_app_dict_shape_is_complete_for_the_admin_templates(self):
        product = model_dict(Product, name="Products")
        groups = regroup_app_list([app_entry("products", [product])])
        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(
            set(group),
            {"name", "app_label", "app_url", "has_module_perms", "models"},
        )
        self.assertEqual(group["app_url"], "/admin/")
        self.assertTrue(group["has_module_perms"])
