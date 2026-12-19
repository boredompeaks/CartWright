from decimal import Decimal

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import Group, User
from django.test import tag

from cart.models import Cart
from common.roles import ROLE_CATALOGUE, ROLE_INVENTORY
from common.testing import ApiTestCase
from orders.models import Order, OrderItem
from products.admin import ProductAdmin
from products.models import Product, StockMovement, StockReservation

ADMIN_PASSWORD = "S3cure-Passphrase!"


def role_staff(role, username):
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=ADMIN_PASSWORD,
        is_staff=True,
    )
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def make_delisted_product(**overrides):
    overrides.setdefault("name", "Recalled Amber")
    overrides["is_active"] = False
    return Product.objects.create(
        description="A fragrance with amber and vanilla notes.",
        price="499.99",
        size=50,
        stock=10,
        category="Amber",
        **overrides,
    )


@tag("products")
class DelistSchemaTests(ApiTestCase):
    def test_field_default_is_pinned_true(self):
        # Hand-written literal, never derived from the fixture: a default of False would silently
        # delist every row a migration touches.
        self.assertIs(Product._meta.get_field("is_active").default, True)

    def test_new_products_are_on_sale_by_default(self):
        product = self.make_product()
        self.assertIs(product.is_active, True)


@tag("products")
class DelistPublicSurfaceTests(ApiTestCase):
    def setUp(self):
        self.active = self.make_product(name="Live Rose", price="100.00")
        self.delisted = make_delisted_product()

    def test_listing_excludes_delisted_products(self):
        res = self.client.get("/api/v1/store/products/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 1)
        self.assertEqual(
            [row["slug"] for row in res.data["results"]], [self.active.slug]
        )

    def test_listing_search_does_not_resurface_delisted(self):
        # The exclusion is the base queryset, so no downstream filter (search/category/price) can
        # reintroduce a delisted row.
        res = self.client.get("/api/v1/store/products/", {"search": self.delisted.name})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 0)

    def test_detail_returns_404_for_delisted_product(self):
        res = self.client.get(f"/api/v1/store/products/{self.delisted.slug}/")
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Product not found")

    def test_delisted_detail_404_is_identical_to_unknown_slug(self):
        # Byte-identical 404s: a distinct answer for "delisted" would confirm the product exists.
        delisted = self.client.get(f"/api/v1/store/products/{self.delisted.slug}/")
        unknown = self.client.get("/api/v1/store/products/no-such-slug/")
        self.assertEqual(delisted.status_code, 404)
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(delisted.data, unknown.data)

    def test_active_product_detail_still_served(self):
        res = self.client.get(f"/api/v1/store/products/{self.active.slug}/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["slug"], self.active.slug)

    def test_cart_add_of_delisted_product_is_refused_as_not_found(self):
        self.seed_session_cart([(self.active, 1)])
        res = self.client.post(
            "/api/v1/store/cart/",
            {"product_id": self.delisted.id, "quantity": 1},
            format="json",
        )
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Product not found")
        cart = Cart.objects.get(session_id=self.client.session.session_key)
        self.assertEqual(cart.items.count(), 1)

    def test_cart_add_refusal_is_identical_to_unknown_product(self):
        self.client.get("/api/v1/store/cart/")
        delisted = self.client.post(
            "/api/v1/store/cart/", {"product_id": self.delisted.id}, format="json"
        )
        unknown = self.client.post(
            "/api/v1/store/cart/", {"product_id": 999999}, format="json"
        )
        self.assertEqual(delisted.status_code, 404)
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(delisted.data, unknown.data)

    def test_cart_add_of_active_product_still_succeeds(self):
        res = self.client.post(
            "/api/v1/store/cart/",
            {"product_id": self.active.id, "quantity": 1},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)


@tag("products")
class DelistCheckoutRefusalTests(ApiTestCase):
    """A delisted product already in the cart blocks checkout, named: the whole-cart 400 tells the customer which line is not buyable and the line survives for a relist."""

    def setUp(self):
        self.buyer = self.make_user("buyer")
        _, self.token = self.api_login("buyer")
        self.product = self.make_product(name="Rose Aurum", price="500.00", stock=10)
        self.seed_session_cart([(self.product, 2)])

    def _delist(self, product):
        Product.objects.filter(pk=product.pk).update(is_active=False)

    def test_checkout_with_delisted_line_is_refused_naming_it(self):
        self._delist(self.product)
        res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data["error"],
            'No longer available for purchase: "Rose Aurum". '
            "Remove the item from the cart to continue.",
        )
        self.assertEqual(
            res.data["details"]["products"],
            [{"id": self.product.id, "name": "Rose Aurum"}],
        )

    def test_refusal_creates_nothing_and_decrements_nothing(self):
        self._delist(self.product)
        self.checkout()
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(OrderItem.objects.count(), 0)
        self.assertEqual(StockReservation.objects.count(), 0)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 10)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_cart_line_survives_the_refusal(self):
        self._delist(self.product)
        self.checkout()
        cart = self.current_cart()
        line = cart.items.get(product=self.product)
        self.assertEqual(line.quantity, 2)

    def test_checkout_succeeds_again_after_relist(self):
        self._delist(self.product)
        refused = self.checkout()
        self.assertEqual(refused.status_code, 400, refused.data)
        Product.objects.filter(pk=self.product.pk).update(is_active=True)
        res = self.checkout()
        self.assertEqual(res.status_code, 201, res.data)

    def test_mixed_cart_refusal_names_only_delisted_lines(self):
        other = self.make_product(name="Live Oud", price="300.00", stock=5)
        self.client.post(
            "/api/v1/store/cart/",
            {"product_id": other.id, "quantity": 1},
            format="json",
        )
        self._delist(self.product)
        res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn('"Rose Aurum"', res.data["error"])
        self.assertNotIn("Live Oud", res.data["error"])
        self.assertEqual(
            res.data["details"]["products"],
            [{"id": self.product.id, "name": "Rose Aurum"}],
        )

    def test_checkout_refusal_names_every_delisted_line_in_plural_form(self):
        second = self.make_product(name="Plain Oud", price="300.00", stock=5)
        self.client.post(
            "/api/v1/store/cart/",
            {"product_id": second.id, "quantity": 1},
            format="json",
        )
        self._delist(self.product)
        self._delist(second)
        res = self.checkout()
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data["error"],
            'No longer available for purchase: "Rose Aurum", "Plain Oud". '
            "Remove these items from the cart to continue.",
        )
        self.assertEqual(
            res.data["details"]["products"],
            [
                {"id": self.product.id, "name": "Rose Aurum"},
                {"id": second.id, "name": "Plain Oud"},
            ],
        )


@tag("products")
class DelistAdminActionTests(ApiTestCase):
    def setUp(self):
        User.objects.create_superuser("padmin", "padmin@example.com", ADMIN_PASSWORD)
        self.assertTrue(self.client.login(username="padmin", password=ADMIN_PASSWORD))
        self.product = self.make_product(name="Plain Oud", stock=3)

    def _run_action(self, action, product):
        return self.client.post(
            "/admin/products/product/",
            {
                "action": action,
                "_selected_action": [str(product.id)],
                "select_across": "0",
            },
            follow=True,
        )

    def test_delist_action_takes_product_off_sale(self):
        res = self._run_action("delist_products", self.product)
        self.assertEqual(res.status_code, 200)
        self.product.refresh_from_db()
        self.assertIs(self.product.is_active, False)

    def test_relist_action_restores_it(self):
        self._run_action("delist_products", self.product)
        res = self._run_action("relist_products", self.product)
        self.assertEqual(res.status_code, 200)
        self.product.refresh_from_db()
        self.assertIs(self.product.is_active, True)

    def test_delist_neither_moves_stock_nor_writes_a_movement(self):
        # Delist is not delete: the stock column and the StockMovement ledger must both be untouched
        # by a state flip.
        self._run_action("delist_products", self.product)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 3)
        self.assertEqual(StockMovement.objects.count(), 0)
        self._run_action("relist_products", self.product)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 3)
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_delist_action_is_logged_in_the_audit_trail(self):
        self._run_action("delist_products", self.product)
        entry = LogEntry.objects.get(object_id=str(self.product.pk), action_flag=CHANGE)
        self.assertIn("off sale", entry.change_message)

    def test_delist_of_already_delisted_is_a_no_op(self):
        self._run_action("delist_products", self.product)
        self._run_action("delist_products", self.product)
        self.product.refresh_from_db()
        self.assertIs(self.product.is_active, False)
        self.assertEqual(
            LogEntry.objects.filter(
                object_id=str(self.product.pk), action_flag=CHANGE
            ).count(),
            1,
        )

    def test_changelist_lists_delisted_products_with_state_column(self):
        # The staff surface is the ONE place a delisted row is visible; without it there would be no
        # way to relist.
        self._run_action("delist_products", self.product)
        res = self.client.get("/admin/products/product/")
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Plain Oud")
        self.assertContains(res, "On sale")


@tag("products")
class DelistAdminCapabilityGateTests(ApiTestCase):
    def test_publish_capability_gates_both_actions(self):
        # Hand-written literal: unpublishing rides products.publish, not products.write -- editing the
        # row is not deciding whether the store sells it.
        self.assertEqual(
            ProductAdmin.action_capabilities["delist_products"], "products.publish"
        )
        self.assertEqual(
            ProductAdmin.action_capabilities["relist_products"], "products.publish"
        )

    def test_delist_and_relist_declare_confirmation(self):
        self.assertEqual(
            ProductAdmin.confirmation_required_actions,
            frozenset({"delist_products", "relist_products"}),
        )

    def test_catalogue_role_can_delist_via_direct_post(self):
        role_staff(ROLE_CATALOGUE, "cat-delister")
        self.assertTrue(
            self.client.login(username="cat-delister", password=ADMIN_PASSWORD)
        )
        product = self.make_product(name="Gate Rose")
        selected = {"_selected_action": [str(product.id)], "select_across": "0"}
        first = self.client.post(
            "/admin/products/product/",
            {"action": "delist_products", **selected},
            follow=True,
        )
        self.assertEqual(first.status_code, 200)
        self.assertNotContains(first, "cannot be undone")
        product.refresh_from_db()
        self.assertIs(product.is_active, True)
        second = self.client.post(
            "/admin/products/product/",
            {"action": "delist_products", "confirm": "yes", **selected},
            follow=True,
        )
        self.assertEqual(second.status_code, 200)
        product.refresh_from_db()
        self.assertIs(product.is_active, False)

    def test_non_holder_cannot_delist_via_direct_post(self):
        role_staff(ROLE_INVENTORY, "inv-delister")
        self.assertTrue(
            self.client.login(username="inv-delister", password=ADMIN_PASSWORD)
        )
        product = self.make_product(name="Gate Oud")
        res = self._post_action("delist_products", product)
        self.assertEqual(res.status_code, 200)
        product.refresh_from_db()
        self.assertIs(product.is_active, True)

    def test_non_holder_cannot_relist_via_direct_post(self):
        role_staff(ROLE_INVENTORY, "inv-relister")
        self.assertTrue(
            self.client.login(username="inv-relister", password=ADMIN_PASSWORD)
        )
        product = make_delisted_product(name="Gate Musk")
        res = self._post_action("relist_products", product)
        self.assertEqual(res.status_code, 200)
        product.refresh_from_db()
        self.assertIs(product.is_active, False)

    def _post_action(self, action, product):
        return self.client.post(
            "/admin/products/product/",
            {
                "action": action,
                "_selected_action": [str(product.id)],
                "select_across": "0",
            },
            follow=True,
        )


@tag("products")
class DelistWritePathScopeTests(ApiTestCase):
    """The public GET refuses a delisted row with the byte-identical 404 an unknown slug gets, while PUT/PATCH/DELETE deliberately still ADDRESS the row for delist -> fix -> relist."""

    def setUp(self):
        self.delisted = make_delisted_product(name="Scope Amber")
        self.staff = self.make_staff()
        self.customer = self.make_user("scope-buyer")

    def _client_for(self, user=None):
        client = self.fresh_client()
        if user is not None:
            self.api_login(user.username, client=client)
        return client

    def test_public_get_of_delisted_is_byte_identical_to_unknown_slug(self):
        # The rendered bytes, not res.data: .data can be rewritten after rendering, so the wire body is
        # what proves an outside client cannot tell "taken off sale" from "never existed".
        delisted = self.client.get(f"/api/v1/store/products/{self.delisted.slug}/")
        unknown = self.client.get("/api/v1/store/products/never-existed/")
        self.assertEqual(delisted.status_code, 404)
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(delisted.content, unknown.content)

    def test_unprivileged_delete_of_delisted_is_denied_and_row_survives(self):
        for label, client in (
            ("anon", self._client_for()),
            ("customer", self._client_for(self.customer)),
        ):
            with self.subTest(caller=label):
                res = client.delete(f"/api/v1/store/products/{self.delisted.slug}/")
                self.assertEqual(res.status_code, 403, res.data)
                self.assertEqual(res.data["error"], "Administrator access is required.")
        self.assertTrue(Product.objects.filter(pk=self.delisted.pk).exists())

    def test_unprivileged_writes_cannot_tell_delisted_from_never_existed(self):
        payloads = {
            "put": {
                "name": "Scope Amber",
                "description": "A fragrance with amber and vanilla notes.",
                "price": "1.00",
                "size": 50,
                "category": "Amber",
            },
            "patch": {"price": "1.00"},
            "delete": None,
        }
        for label, client in (
            ("anon", self._client_for()),
            ("customer", self._client_for(self.customer)),
        ):
            for method, payload in payloads.items():
                with self.subTest(caller=label, method=method.upper()):
                    delisted = getattr(client, method)(
                        f"/api/v1/store/products/{self.delisted.slug}/",
                        payload,
                        format="json",
                    )
                    unknown = getattr(client, method)(
                        "/api/v1/store/products/never-existed/", payload, format="json"
                    )
                    self.assertEqual(delisted.status_code, 403, delisted.data)
                    self.assertEqual(unknown.status_code, 403, unknown.data)
                    self.assertEqual(delisted.content, unknown.content)
        self.assertTrue(Product.objects.filter(pk=self.delisted.pk).exists())

    def test_privileged_patch_addresses_delisted_row_for_the_price_fix(self):
        # The write path addresses the off-sale row on purpose (delist -> fix the price -> relist), and
        # the edit does not flip it back on sale.
        client = self._client_for(self.staff)
        res = client.patch(
            f"/api/v1/store/products/{self.delisted.slug}/",
            {"price": "399.99"},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.delisted.refresh_from_db()
        # This fixture is a variant-less legacy product, so the price
        # fix writes the legacy column (variant products route it to
        # the sole variant instead — see ProductWritePermissionTests).
        self.assertEqual(self.delisted.price, Decimal("399.99"))
        self.assertEqual(res.data["price"], "399.99")
        self.assertIs(self.delisted.is_active, False)

    def test_privileged_put_addresses_delisted_row(self):
        client = self._client_for(self.staff)
        res = client.put(
            f"/api/v1/store/products/{self.delisted.slug}/",
            {
                "name": "Scope Amber Clearance",
                "description": "A fragrance with amber and vanilla notes.",
                "price": "299.99",
                "size": 50,
                "category": "Amber",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.delisted.refresh_from_db()
        self.assertEqual(self.delisted.price, Decimal("299.99"))
        self.assertEqual(res.data["price"], "299.99")
        self.assertIs(self.delisted.is_active, False)

    def test_privileged_delete_of_delisted_row_is_204_by_design(self):
        # DELIBERATE, not an inconsistency with the public GET's 404: the write path addresses delisted
        # rows so staff can run delist -> fix -> relist; keep the 204, a 404 would hide the row from its own edit path.
        client = self._client_for(self.staff)
        res = client.delete(f"/api/v1/store/products/{self.delisted.slug}/")
        self.assertEqual(res.status_code, 204, res.data)
        self.assertFalse(Product.objects.filter(pk=self.delisted.pk).exists())
