import threading

from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings, tag
from rest_framework.test import APIClient

from common.testing import ApiTestCase
from products.models import Product


def _rows():
    from accounts.models import WishlistItem

    return WishlistItem.objects.all()


def _listed_ids(res):
    return [row["product"]["id"] for row in res.data["results"]]


@tag("accounts")
class WishlistApiTests(ApiTestCase):
    LIST = "/api/v1/account/wishlist/"
    LEGACY_LIST = "/api/v1/account/wishlist/"

    def setUp(self):
        self.user = self.make_user()
        self.api_login(self.user.username)
        self.p1 = self.make_product(name="Rose Aurum", price="499.99", stock=10)
        self.p2 = self.make_product(name="Citrus Nero", price="299.50", stock=5)

    def _add(self, product_id, client=None):
        return (client or self.client).post(
            self.LIST, {"product_id": product_id}, format="json"
        )

    def _detail(self, pk):
        return f"{self.LIST}{pk}/"

    def test_add_then_list_contains_literal_pks_in_added_order(self):
        first = self._add(self.p1.id)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(first.data["product"]["id"], self.p1.id)
        self.assertEqual(first.data["product"]["name"], "Rose Aurum")
        self.assertEqual(first.data["product"]["price"], "499.99")
        self.assertEqual(first.data["product"]["stock"], 10)
        self.assertEqual(
            set(first.data["product"]),
            {
                "id",
                "name",
                "slug",
                "description",
                "price",
                "size",
                "stock",
                "category",
                "image",
                "created_at",
                "in_stock",
                "variant_count",
                "variants",
                "gallery",
            },
        )
        second = self._add(self.p2.id)
        self.assertEqual(second.status_code, 201, second.data)
        res = self.client.get(self.LIST)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 2)
        self.assertEqual(_listed_ids(res), [self.p1.id, self.p2.id])
        self.assertEqual(
            [row["id"] for row in res.data["results"]],
            [first.data["id"], second.data["id"]],
        )
        self.assertIn("added_at", res.data["results"][0])

    def test_duplicate_add_is_idempotent_200_same_entry(self):
        first = self._add(self.p1.id)
        self.assertEqual(first.status_code, 201, first.data)
        dup = self._add(self.p1.id)
        self.assertEqual(dup.status_code, 200, dup.data)
        self.assertEqual(dup.data["id"], first.data["id"])
        self.assertEqual(dup.data["product"]["id"], self.p1.id)
        self.assertEqual(_rows().filter(user=self.user).count(), 1)
        res = self.client.get(self.LIST)
        self.assertEqual(_listed_ids(res), [self.p1.id])

    def test_remove_then_list_empty_and_absent_remove_404(self):
        entry_id = self._add(self.p1.id).data["id"]
        res = self.client.delete(self._detail(entry_id))
        self.assertEqual(res.status_code, 204, res.data)
        listed = self.client.get(self.LIST)
        self.assertEqual(listed.data["count"], 0)
        self.assertEqual(listed.data["results"], [])
        self.assertEqual(self.client.delete(self._detail(entry_id)).status_code, 404)
        self.assertEqual(self.client.delete(self._detail(999999)).status_code, 404)

    def test_guest_401_on_all_three_verbs_both_mounts(self):
        anon = self.fresh_client()
        self.assertEqual(anon.get(self.LIST).status_code, 401)
        self.assertEqual(self._add(self.p1.id, client=anon).status_code, 401)
        self.assertEqual(anon.delete(self._detail(999999)).status_code, 401)
        self.assertEqual(anon.get(self.LEGACY_LIST).status_code, 401)
        self.assertEqual(_rows().count(), 0)

    def test_cross_user_list_empty_and_delete_404_row_retained(self):
        entry_id = self._add(self.p1.id).data["id"]
        other = self.make_user(username="intruder")
        intruder = self.fresh_client()
        self.api_login(other.username, client=intruder)
        listed = intruder.get(self.LIST)
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data["count"], 0)
        self.assertEqual(listed.data["results"], [])
        self.assertEqual(intruder.delete(self._detail(entry_id)).status_code, 404)
        self.assertTrue(_rows().filter(pk=entry_id).exists())
        mine = self.client.get(self.LIST)
        self.assertEqual(_listed_ids(mine), [self.p1.id])

    def test_delisted_excluded_from_list_row_retained_add_404_delete_still_204(self):
        entry_id = self._add(self.p1.id).data["id"]
        Product.objects.filter(pk=self.p1.pk).update(is_active=False)
        listed = self.client.get(self.LIST)
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data["count"], 0)
        self.assertEqual(listed.data["results"], [])
        self.assertTrue(_rows().filter(pk=entry_id).exists())
        # Adding a delisted or unknown product is the uniform 404.
        self.assertEqual(self._add(self.p1.id).status_code, 404)
        self.assertEqual(self._add(999999).status_code, 404)
        # The retained row can still be cleaned up by its owner.
        self.assertEqual(self.client.delete(self._detail(entry_id)).status_code, 204)
        self.assertFalse(_rows().filter(pk=entry_id).exists())

    def test_missing_or_noninteger_product_id_400(self):
        missing = self.client.post(self.LIST, {}, format="json")
        self.assertEqual(missing.status_code, 400, missing.data)
        bad = self.client.post(self.LIST, {"product_id": "abc"}, format="json")
        self.assertEqual(bad.status_code, 400, bad.data)
        self.assertEqual(_rows().count(), 0)

    @override_settings(PRODUCTS_PAGE_SIZE=2)
    def test_pagination_shape_matches_house_style(self):
        p3 = self.make_product(name="Amber Sol", price="100.00", stock=1)
        for product in (self.p1, self.p2, p3):
            _rows().create(user=self.user, product=product)
        page1 = self.client.get(self.LIST)
        self.assertEqual(page1.status_code, 200, page1.data)
        self.assertEqual(
            set(page1.data),
            {
                "count",
                "total_pages",
                "current_page",
                "next_page",
                "previous_page",
                "results",
            },
        )
        self.assertEqual(page1.data["count"], 3)
        self.assertEqual(page1.data["total_pages"], 2)
        self.assertEqual(page1.data["current_page"], 1)
        self.assertIs(page1.data["next_page"], True)
        self.assertIs(page1.data["previous_page"], False)
        self.assertEqual(_listed_ids(page1), [self.p1.id, self.p2.id])
        page2 = self.client.get(f"{self.LIST}?page=2")
        self.assertEqual(page2.data["current_page"], 2)
        self.assertIs(page2.data["next_page"], False)
        self.assertIs(page2.data["previous_page"], True)
        self.assertEqual(_listed_ids(page2), [p3.id])

    def test_list_orders_by_added_at_then_id_not_id_alone(self):
        from datetime import timedelta

        first = _rows().create(user=self.user, product=self.p1)
        second = _rows().create(user=self.user, product=self.p2)
        self.assertLess(first.pk, second.pk)
        # Backdate the later row: added_at order now disagrees with id order.
        _rows().filter(pk=second.pk).update(added_at=first.added_at - timedelta(days=1))
        listed = self.client.get(self.LIST)
        self.assertEqual(_listed_ids(listed), [self.p2.id, self.p1.id])
        # Equal added_at falls back to id order (the total-order tiebreaker).
        _rows().filter(pk=second.pk).update(added_at=first.added_at)
        listed = self.client.get(self.LIST)
        self.assertEqual(_listed_ids(listed), [self.p1.id, self.p2.id])

    def test_variants_in_catalogue_position_order_on_add_dup_and_list(self):
        # Insertion order (Zeta before Alpha) differs from position order.
        self.make_variant(
            product=self.p1,
            name="Zeta",
            sku="WL-ZETA",
            price="10.00",
            stock=1,
            position=2,
        )
        self.make_variant(
            product=self.p1,
            name="Alpha",
            sku="WL-ALPHA",
            price="10.00",
            stock=1,
            position=1,
        )
        expected = ["Default", "Alpha", "Zeta"]
        first = self._add(self.p1.id)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(
            [v["name"] for v in first.data["product"]["variants"]], expected
        )
        dup = self._add(self.p1.id)
        self.assertEqual([v["name"] for v in dup.data["product"]["variants"]], expected)
        listed = self.client.get(self.LIST)
        self.assertEqual(
            [v["name"] for v in listed.data["results"][0]["product"]["variants"]],
            expected,
        )

    def test_no_active_variant_product_add_404_list_excluded_row_retained(self):
        from products.models import ProductVariant

        hidden = Product.objects.create(
            name="Hidden Rose",
            description="All variants retired.",
            price="10.00",
            size=50,
            stock=0,
            category="Floral",
        )
        ProductVariant.objects.create(
            product=hidden, name="Retired", sku="WL-RETIRED", stock=0, is_active=False
        )
        self.assertEqual(self._add(hidden.id).status_code, 404)
        self._add(self.p1.id)
        entry = _rows().create(user=self.user, product=hidden)
        listed = self.client.get(self.LIST)
        self.assertEqual(_listed_ids(listed), [self.p1.id])
        self.assertTrue(_rows().filter(pk=entry.pk).exists())
        self.assertEqual(self.client.delete(self._detail(entry.pk)).status_code, 204)

    def test_legacy_alias_serves_same_surface(self):
        res = self.client.post(
            self.LEGACY_LIST, {"product_id": self.p1.id}, format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        listed = self.client.get(self.LEGACY_LIST)
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(_listed_ids(listed), [self.p1.id])

    def test_only_unique_constraint_indexes_user_product_pair(self):
        # PR208-delta1: the unique constraint already indexes (user, product).
        from accounts.models import WishlistItem

        self.assertEqual(WishlistItem._meta.indexes, [])
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(
                cursor, WishlistItem._meta.db_table
            )
        pair = {
            name: info
            for name, info in constraints.items()
            if info["columns"] == ["user_id", "product_id"]
        }
        self.assertEqual(set(pair), {"uniq_user_product_wishlist"})
        self.assertTrue(pair["uniq_user_product_wishlist"]["unique"])
        user_leading = {
            name
            for name, info in constraints.items()
            if info["columns"][:1] == ["user_id"] and (info["index"] or info["unique"])
        }
        self.assertEqual(len(user_leading), 2)
        self.assertIn("uniq_user_product_wishlist", user_leading)


@tag("accounts")
class WishlistRaceTests(TransactionTestCase):
    """Concurrent duplicate adds: unique constraint, one winner, no 500."""

    def setUp(self):
        cache.clear()
        from django.contrib.auth.models import User

        self.user = User.objects.create_user(
            username="racer", password="S3cure-Passphrase!"
        )
        self.product = Product.objects.create(
            name="Race Rose",
            description="Contended wishlist product.",
            price="10.00",
            size=50,
            stock=100,
            category="Floral",
        )

    def _race(self, attempts=4):
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for multi-connection contention")
        barrier = threading.Barrier(attempts)
        results = {}
        lock = threading.Lock()

        def run(index):
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=self.user)
            try:
                barrier.wait(timeout=10)
                res = client.post(
                    "/api/v1/account/wishlist/",
                    {"product_id": self.product.id},
                    format="json",
                )
                entry = (
                    res.status_code,
                    res.data.get("id") if isinstance(res.data, dict) else None,
                )
            except Exception as exc:  # noqa: BLE001 - surfaced by assertions
                entry = ("error", repr(exc))
            finally:
                connection.close()
            with lock:
                results[index] = entry

        threads = [threading.Thread(target=run, args=(i,)) for i in range(attempts)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse([t for t in threads if t.is_alive()], "a race thread hung")
        close_old_connections()
        return [results[i] for i in range(attempts)]

    def test_concurrent_duplicate_adds_one_201_rest_200_one_row(self):
        for _ in range(3):
            _rows().filter(user=self.user).delete()
            cache.clear()
            results = self._race()
            self.assertEqual(
                sorted(code for code, _ in results), [200, 200, 200, 201], results
            )
            self.assertEqual(len({entry_id for _, entry_id in results}), 1, results)
            self.assertEqual(
                _rows().filter(user=self.user, product=self.product).count(),
                1,
            )
