"""Admin polish: tax-regime fields, merchant labels, titles, empty states, tips."""

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth.models import User
from django.template import Context, Template
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from products.models import Product
from shipping.models import ShippingMethod, ShippingRate

TEST_PASSWORD = "S3cure-Passphrase!"


def make_superuser(username="polish-root"):
    return User.objects.create_superuser(
        username, f"{username}@example.com", TEST_PASSWORD
    )


def make_product(name="Polish Rose", is_active=True):
    return Product.objects.create(
        name=name,
        description="A product used by admin polish tests.",
        price=Decimal("10.00"),
        size=50,
        stock=2,
        category="Floral",
        is_active=is_active,
    )


def render_tip(key="slug", text="Helpful text.", seen=()):
    request = RequestFactory().get("/admin/")
    request.staff_preferences = SimpleNamespace(tooltips_seen=tuple(seen))
    template = Template("{% load help %}{% help_tip key text %}")
    return template.render(Context({"request": request, "key": key, "text": text}))


class HelpTipTagTests(TestCase):
    def test_renders_a_focusable_trigger_with_escaped_text(self):
        html = render_tip(key="slug", text='Use <b>"quotes"</b>')

        self.assertIn('class="bo-tip"', html)
        self.assertIn('data-bo-tip-key="slug"', html)
        self.assertIn('data-bo-tip="Use &lt;b&gt;&quot;quotes&quot;&lt;/b&gt;"', html)
        self.assertIn('tabindex="0"', html)
        self.assertIn('role="note"', html)
        self.assertIn('aria-label="Use &lt;b&gt;&quot;quotes&quot;&lt;/b&gt;"', html)
        self.assertIn(">?</span>", html)

    def test_renders_nothing_when_the_key_is_already_dismissed(self):
        self.assertEqual(render_tip(key="slug", seen=("slug",)).strip(), "")

    def test_renders_when_request_has_no_resolved_preferences(self):
        request = RequestFactory().get("/admin/")
        template = Template("{% load help %}{% help_tip 'slug' 'Text' %}")
        html = template.render(Context({"request": request}))
        self.assertIn('data-bo-tip-key="slug"', html)

    def test_renders_without_a_request_context(self):
        template = Template("{% load help %}{% help_tip 'slug' 'Text' %}")
        html = template.render(Context({}))
        self.assertIn('data-bo-tip-key="slug"', html)


class AdminBaseAssetsTests(TestCase):
    def setUp(self):
        self.client.force_login(make_superuser())

    def test_staff_admin_pages_load_backoffice_css_and_tooltips_js(self):
        res = self.client.get(reverse("admin:products_product_changelist"))

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "backoffice/backoffice.css")
        self.assertContains(res, "backoffice/tooltips.js")
        self.assertContains(res, "backoffice/theme.js")


class ProductAdminTaxRegimeTests(TestCase):
    def setUp(self):
        self.client.force_login(make_superuser("polish-tax"))

    def test_tax_fields_are_generic_and_shown_under_both_regimes(self):
        for regime in ("IN-GST", "EU-VAT"):
            with self.subTest(regime=regime), override_settings(TAX_REGIME=regime):
                product_res = self.client.get(reverse("admin:products_product_add"))
                self.assertEqual(product_res.status_code, 200)
                self.assertContains(product_res, 'name="tax_code"')
                self.assertContains(product_res, 'name="hsn_code"')
                # Product owns tax; the label is generic (no GST gating).
                self.assertContains(product_res, "HSN code")
                self.assertNotContains(product_res, "HSN code (GST)")

    def test_variant_admin_never_exposes_tax_fields(self):
        for regime in ("IN-GST", "EU-VAT"):
            with self.subTest(regime=regime), override_settings(TAX_REGIME=regime):
                variant_res = self.client.get(
                    reverse("admin:products_productvariant_add")
                )
                self.assertEqual(variant_res.status_code, 200)
                self.assertNotContains(variant_res, 'name="tax_code"')
                self.assertNotContains(variant_res, 'name="hsn_code"')

    @override_settings(TAX_REGIME="EU-VAT")
    def test_tax_fields_are_visible_and_keep_their_stored_values(self):
        product = make_product()
        Product.objects.filter(pk=product.pk).update(
            tax_code="HSN-TEST", hsn_code="9999"
        )
        res = self.client.get(
            reverse("admin:products_product_change", args=[product.pk])
        )
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'name="hsn_code"')
        self.assertContains(res, 'value="9999"')
        product.refresh_from_db()
        self.assertEqual(product.tax_code, "HSN-TEST")
        self.assertEqual(product.hsn_code, "9999")


@override_settings(TAX_REGIME="IN-GST")
class MerchantLabelTests(TestCase):
    def setUp(self):
        self.root = make_superuser("polish-label")
        self.client.force_login(self.root)

    def test_product_form_uses_merchant_labels_and_help_text(self):
        request = RequestFactory().get("/admin/products/product/add/")
        request.user = self.root
        form = admin.site._registry[Product].get_form(request)()

        self.assertEqual(form._meta.labels["slug"], "Web address")
        self.assertEqual(
            form._meta.help_texts["slug"],
            "Preview generated from the product name; saved automatically.",
        )
        self.assertEqual(form.fields["hsn_code"].label, "HSN code")

    def test_product_change_page_renders_the_merchant_label(self):
        res = self.client.get(reverse("admin:products_product_add"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Web address")
        self.assertContains(
            res, "Preview generated from the product name; saved automatically."
        )
        self.assertContains(res, "HSN code")
        self.assertNotContains(res, "HSN code (GST)")


class ActiveFilterTests(TestCase):
    def setUp(self):
        self.client.force_login(make_superuser("polish-filter"))
        make_product(name="Active Rose", is_active=True)
        make_product(name="Retired Rose", is_active=False)

    def test_existing_is_active_query_parameter_still_filters(self):
        res = self.client.get(
            reverse("admin:products_product_changelist") + "?is_active__exact=0"
        )

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Retired Rose")
        self.assertNotContains(res, "Active Rose")
        self.assertContains(res, "Active?")

    def test_an_unusable_filter_says_the_list_is_unfiltered(self):
        url = reverse("admin:products_product_changelist")
        for query in ("is_active__exact=2", "no_such_field=1"):
            with self.subTest(query=query):
                res = self.client.get(f"{url}?{query}", follow=True)
                self.assertEqual(res.redirect_chain, [(f"{url}?e=1", 302)])
                self.assertContains(res, "this is the full list")

    def test_a_filter_chosen_after_the_redirect_carries_no_warning(self):
        url = reverse("admin:products_product_changelist")
        for query in ("", "?e=1&is_active__exact=0"):
            with self.subTest(query=query):
                res = self.client.get(url + query)
                self.assertNotContains(res, "this is the full list")


class RefusedChangeListTests(TestCase):
    def setUp(self):
        self.client.force_login(make_superuser("polish-refused"))
        make_product(name="Active Rose", is_active=True)
        self.url = reverse("admin:products_product_changelist")

    def test_a_refused_action_says_nothing_was_changed(self):
        res = self.client.post(
            f"{self.url}?is_active__exact=2",
            {
                "action": "delete_selected",
                "select_across": "1",
                "_selected_action": [str(Product.objects.get().pk)],
                "post": "yes",
            },
            follow=True,
        )
        self.assertContains(res, "Nothing was changed.")
        self.assertEqual(Product.objects.count(), 1)

    def test_a_page_past_the_end_keeps_the_filters_and_blames_none(self):
        # Django only checks the page number of a list that has a second page.
        make_product(name="Second Rose", is_active=True)
        paged = patch.object(admin.site._registry[Product], "list_per_page", 1)
        paged.start()
        self.addCleanup(paged.stop)
        res = self.client.get(f"{self.url}?is_active__exact=1&p=99", follow=True)
        self.assertEqual(res.redirect_chain, [(f"{self.url}?is_active__exact=1", 302)])
        self.assertNotContains(res, "was not valid")

    def test_a_bad_filter_on_a_late_page_is_still_reported(self):
        res = self.client.get(f"{self.url}?is_active__exact=2&p=99", follow=True)
        self.assertContains(res, "this is the full list")

    def test_a_one_choice_filter_is_not_dropped(self):
        method = ShippingMethod.objects.create(code="only", name="Only")
        ShippingRate.objects.create(method=method, amount=Decimal("5.00"))
        url = reverse("admin:shipping_shippingrate_changelist")
        for value, shown in ((method.pk, 1), (method.pk + 1, 0)):
            with self.subTest(value=value):
                res = self.client.get(f"{url}?method__id__exact={value}")
                self.assertEqual(res.context["cl"].result_count, shown)


class ChangeListPolishTests(TestCase):
    def setUp(self):
        self.client.force_login(make_superuser("polish-list"))

    def test_product_list_uses_a_merchant_title_and_empty_state_cta(self):
        res = self.client.get(reverse("admin:products_product_changelist"))

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "<h1>Products</h1>")
        self.assertNotContains(res, "Select product to change")
        self.assertContains(res, "No products yet.")
        self.assertContains(res, "bo-empty-cta")
        self.assertContains(res, f'href="{reverse("admin:products_product_add")}"')

    def test_empty_state_disappears_when_rows_exist(self):
        make_product(name="Visible Rose")
        res = self.client.get(reverse("admin:products_product_changelist"))

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "<h1>Products</h1>")
        self.assertNotContains(res, "No products yet.")
        self.assertNotContains(res, "bo-empty-cta")

    def test_empty_state_is_suppressed_by_a_search_or_filter(self):
        search = self.client.get(
            reverse("admin:products_product_changelist") + "?q=zzz"
        )
        self.assertEqual(search.status_code, 200)
        self.assertNotContains(search, "No products yet.")

        filtered = self.client.get(
            reverse("admin:products_product_changelist") + "?is_active__exact=1"
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertNotContains(filtered, "No products yet.")

    def test_order_list_uses_a_merchant_title_and_empty_state_cta(self):
        res = self.client.get(reverse("admin:orders_order_changelist"))

        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "<h1>Orders</h1>")
        self.assertNotContains(res, "Select order to change")
        self.assertContains(res, "No orders yet.")

    def test_change_list_shows_the_filter_hint_tip(self):
        res = self.client.get(reverse("admin:products_product_changelist"))
        self.assertContains(res, 'data-bo-tip-key="list.filters"')


@override_settings(TAX_REGIME="IN-GST")
class ProductTipPlacementTests(TestCase):
    def setUp(self):
        self.root = make_superuser("polish-tips")
        self.client.force_login(self.root)

    def test_product_change_form_uses_js_injected_question_tips(self):
        res = self.client.get(reverse("admin:products_product_add"))

        self.assertEqual(res.status_code, 200)
        # The old prose panel is gone; tips are injected by the form script.
        self.assertNotContains(res, "About these fields")
        self.assertContains(res, "backoffice/product-form.js")
        self.assertContains(res, "backoffice/tooltips.js")

        script = (
            Path(__file__).resolve().parent.parent
            / "backoffice"
            / "static"
            / "backoffice"
            / "product-form.js"
        ).read_text(encoding="utf-8")
        for key in (
            "product.slug",
            "product.hsn_code",
            "product.tax_code",
            "product.variants",
            "product.images",
        ):
            with self.subTest(key=key):
                self.assertIn(key, script)
        for removed in ("product.price", "product.stock", "product.size"):
            with self.subTest(removed=removed):
                self.assertNotIn(removed, script)
