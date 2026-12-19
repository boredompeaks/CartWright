import threading
import time
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, tag
from rest_framework.test import APIClient

import cart.views as cart_views
from cart.models import Cart, CartItem
from products.models import Product, ProductVariant

CONFLICT = "Product already in cart with a different variant"


@tag("cart")
class CartVariantRaceTests(TransactionTestCase):
    """Multi-variant cart write races on real PostgreSQL (PR198-delta1).

    Each race loops so a merely serialized pass on the old code cannot
    masquerade as a fix: on head every interleaving must land correct.
    """

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="racer", password="S3cure-Passphrase!"
        )
        self.cart = Cart.objects.create(user=self.user)
        self.product = Product.objects.create(
            name="Race Rose",
            description="Contended cart product.",
            price=Decimal("10.00"),
            size=50,
            stock=100,
            category="Floral",
        )
        self.variant_a = ProductVariant.objects.create(
            product=self.product,
            name="A",
            sku="PR198-A",
            price=Decimal("10.00"),
            stock=100,
        )
        self.variant_b = ProductVariant.objects.create(
            product=self.product,
            name="B",
            sku="PR198-B",
            price=Decimal("20.00"),
            stock=100,
        )
        self.variant_c = ProductVariant.objects.create(
            product=self.product,
            name="C",
            sku="PR198-C",
            price=Decimal("30.00"),
            stock=100,
        )

    def _line(self, variant, quantity):
        return CartItem.objects.create(
            cart=self.cart, product=self.product, variant=variant, quantity=quantity
        )

    def _reset_lines(self):
        CartItem.objects.filter(cart=self.cart).delete()

    def _lines(self):
        lines = [
            (item.variant_id, item.quantity)
            for item in CartItem.objects.filter(cart=self.cart)
        ]
        return sorted(lines, key=lambda line: (line[0] is not None, line[0] or 0))

    def _race(self, attempts):
        """Fire one callable per thread at a barrier; record (status, error)."""
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for two-connection contention")
        barrier = threading.Barrier(len(attempts))
        results = {}
        lock = threading.Lock()

        def run(index, attempt):
            close_old_connections()
            client = APIClient()
            client.force_authenticate(user=self.user)
            try:
                barrier.wait(timeout=10)
                response = attempt(client)
                data = response.data if isinstance(response.data, dict) else {}
                entry = (response.status_code, data.get("error"))
            except Exception as exc:  # noqa: BLE001 - surfaced by assertions
                entry = ("error", repr(exc))
            finally:
                connection.close()
            with lock:
                results[index] = entry

        threads = [
            threading.Thread(target=run, args=(index, attempt))
            for index, attempt in enumerate(attempts)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse([t for t in threads if t.is_alive()], "a race thread hung")
        close_old_connections()
        return [results[i] for i in range(len(attempts))]

    def test_patch_patch_same_free_variant_one_wins_other_400(self):
        for _ in range(5):
            self._reset_lines()
            item_b = self._line(self.variant_b, 1)
            item_c = self._line(self.variant_c, 1)
            payload = {"quantity": 2, "variant_id": self.variant_a.id}
            results = self._race(
                [
                    lambda client, item_b=item_b, payload=payload: client.patch(
                        f"/api/v1/store/cart/{item_b.id}/", payload, format="json"
                    ),
                    lambda client, item_c=item_c, payload=payload: client.patch(
                        f"/api/v1/store/cart/{item_c.id}/", payload, format="json"
                    ),
                ]
            )
            self.assertEqual(sorted(code for code, _ in results), [200, 400], results)
            loser = next(entry for entry in results if entry[0] == 400)
            self.assertEqual(loser[1], CONFLICT, results)
            lines = self._lines()
            self.assertEqual(len(lines), 2, lines)
            self.assertIn((self.variant_a.id, 2), lines, lines)
            other = next(line for line in lines if line[0] != self.variant_a.id)
            self.assertIn(
                other, [(self.variant_b.id, 1), (self.variant_c.id, 1)], lines
            )

    def test_add_during_patch_never_500_and_cart_consistent(self):
        for _ in range(5):
            self._reset_lines()
            self._line(None, 2)
            item_b = self._line(self.variant_b, 3)
            results = self._race(
                [
                    lambda client, item_b=item_b: client.patch(
                        f"/api/v1/store/cart/{item_b.id}/",
                        {"quantity": 4, "variant_id": self.variant_a.id},
                        format="json",
                    ),
                    lambda client: client.post(
                        "/api/v1/store/cart/",
                        {
                            "product_id": self.product.id,
                            "variant_id": self.variant_a.id,
                            "quantity": 1,
                        },
                        format="json",
                    ),
                ]
            )
            self.assertEqual(results[1], (201, None), results)
            self.assertIn(results[0][0], (200, 400), results)
            if results[0][0] == 400:
                self.assertEqual(results[0][1], CONFLICT, results)
            # POST adopted the legacy line, or merged into the PATCHed A line;
            # both shapes keep every unit attributed exactly once.
            self.assertIn(
                self._lines(),
                [
                    [(self.variant_a.id, 3), (self.variant_b.id, 3)],
                    [(None, 2), (self.variant_a.id, 5)],
                ],
            )

    def test_two_adds_adopting_one_legacy_line_keep_both_variants(self):
        for _ in range(5):
            self._reset_lines()
            self._line(None, 2)
            results = self._race(
                [
                    lambda client: client.post(
                        "/api/v1/store/cart/",
                        {
                            "product_id": self.product.id,
                            "variant_id": self.variant_a.id,
                            "quantity": 1,
                        },
                        format="json",
                    ),
                    lambda client: client.post(
                        "/api/v1/store/cart/",
                        {
                            "product_id": self.product.id,
                            "variant_id": self.variant_b.id,
                            "quantity": 1,
                        },
                        format="json",
                    ),
                ]
            )
            self.assertEqual(results, [(201, None), (201, None)], results)
            self.assertIn(
                self._lines(),
                [
                    [(self.variant_a.id, 1), (self.variant_b.id, 3)],
                    [(self.variant_a.id, 3), (self.variant_b.id, 1)],
                ],
            )

    def test_same_variant_add_race_unchanged_one_line_qty_two(self):
        # Characterization: this race already converged pre-fix via the
        # create-path IntegrityError refetch; the delta must not regress it.
        for _ in range(3):
            self._reset_lines()
            payload = {
                "product_id": self.product.id,
                "variant_id": self.variant_a.id,
                "quantity": 1,
            }
            results = self._race(
                [
                    lambda client, payload=payload: client.post(
                        "/api/v1/store/cart/", payload, format="json"
                    ),
                    lambda client, payload=payload: client.post(
                        "/api/v1/store/cart/", payload, format="json"
                    ),
                ]
            )
            self.assertEqual(results, [(201, None), (201, None)], results)
            self.assertEqual(self._lines(), [(self.variant_a.id, 2)])

    def test_two_same_variant_adds_adopting_legacy_line_keep_every_unit(self):
        # PR198-delta2: one adopter folds qty in, the loser refetch-merges.
        for _ in range(5):
            self._reset_lines()
            self._line(None, 2)
            payload = {
                "product_id": self.product.id,
                "variant_id": self.variant_a.id,
                "quantity": 1,
            }
            results = self._race(
                [
                    lambda client, payload=payload: client.post(
                        "/api/v1/store/cart/", payload, format="json"
                    ),
                    lambda client, payload=payload: client.post(
                        "/api/v1/store/cart/", payload, format="json"
                    ),
                ]
            )
            self.assertEqual(results, [(201, None), (201, None)], results)
            self.assertEqual(self._lines(), [(self.variant_a.id, 4)])

    def test_adoption_never_shows_variant_with_old_quantity(self):
        # PR198-delta2: during the widened window a reader sees only
        # (None, 2) or (A, 3) - never the torn (A, 2).
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for two-connection contention")
        for _ in range(3):
            self._reset_lines()
            legacy = self._line(None, 2)
            window_open = threading.Event()
            original = cart_views._line_variant_unavailable

            def slow_gate(
                product,
                gated_variant,
                window_open=window_open,
                original=original,
            ):
                window_open.set()
                time.sleep(0.5)
                return original(product, gated_variant)

            observed, during = [], []
            outcome = []

            def add(outcome=outcome):
                close_old_connections()
                client = APIClient()
                client.force_authenticate(user=self.user)
                try:
                    response = client.post(
                        "/api/v1/store/cart/",
                        {
                            "product_id": self.product.id,
                            "variant_id": self.variant_a.id,
                            "quantity": 1,
                        },
                        format="json",
                    )
                    outcome.append(response.status_code)
                finally:
                    connection.close()

            with patch.object(cart_views, "_line_variant_unavailable", slow_gate):
                thread = threading.Thread(target=add)
                thread.start()
                while thread.is_alive():
                    state = (
                        CartItem.objects.filter(pk=legacy.pk)
                        .values_list("variant_id", "quantity")
                        .first()
                    )
                    observed.append(state)
                    if window_open.is_set():
                        during.append(state)
                    time.sleep(0.001)
                thread.join(timeout=30)
            close_old_connections()
            self.assertEqual(outcome, [201], outcome)
            self.assertTrue(window_open.is_set(), observed)
            self.assertTrue(during, observed)
            self.assertLessEqual(
                set(during), {(None, 2), (self.variant_a.id, 3)}, during
            )
            self.assertEqual(self._lines(), [(self.variant_a.id, 3)])

    def test_patch_between_lookup_and_adoption_cannot_exceed_stock(self):
        # PR198-delta3: PATCH commits between lookup and adoption UPDATE;
        # the locked qty must gate the F() increment (never 201 over stock).
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for two-connection contention")
        self._reset_lines()
        self.variant_a.stock = 5
        self.variant_a.save(update_fields=["stock"])
        legacy = self._line(None, 2)
        original = cart_views._cart_available
        state = threading.local()
        window_open = threading.Event()

        def slow_available(product, variant):
            state.calls = getattr(state, "calls", 0) + 1
            if threading.current_thread().name == "writer" and state.calls == 2:
                window_open.set()
                time.sleep(0.4)
            return original(product, variant)

        outcome = {}

        def writer():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(user=self.user)
                with patch.object(cart_views, "_cart_available", slow_available):
                    response = client.post(
                        "/api/v1/store/cart/",
                        {
                            "product_id": self.product.id,
                            "variant_id": self.variant_a.id,
                            "quantity": 1,
                        },
                        format="json",
                    )
                outcome["add"] = (response.status_code, response.data.get("error"))
            finally:
                connection.close()

        thread = threading.Thread(target=writer, name="writer")
        thread.start()
        self.assertTrue(window_open.wait(timeout=10), "window never opened")
        client = APIClient()
        client.force_authenticate(user=self.user)
        patch_response = client.patch(
            f"/api/v1/store/cart/{legacy.id}/", {"quantity": 5}, format="json"
        )
        thread.join(timeout=30)
        close_old_connections()
        self.assertEqual(patch_response.status_code, 200, patch_response.data)
        self.assertEqual(outcome.get("add"), (400, "Not enough stock"), outcome)
        self.assertEqual(self._lines(), [(None, 5)])

    def test_three_same_variant_adds_adopting_legacy_line_keep_every_unit(self):
        # PR198-delta3: loser refetch-merges must not lose a unit (P3).
        for _ in range(5):
            self._reset_lines()
            self._line(None, 2)
            payload = {
                "product_id": self.product.id,
                "variant_id": self.variant_a.id,
                "quantity": 1,
            }
            results = self._race(
                [
                    lambda client, payload=payload: client.post(
                        "/api/v1/store/cart/", payload, format="json"
                    ),
                    lambda client, payload=payload: client.post(
                        "/api/v1/store/cart/", payload, format="json"
                    ),
                    lambda client, payload=payload: client.post(
                        "/api/v1/store/cart/", payload, format="json"
                    ),
                ]
            )
            self.assertEqual(results, [(201, None)] * 3, results)
            self.assertEqual(self._lines(), [(self.variant_a.id, 5)])

    def test_three_same_variant_adds_never_exceed_variant_stock(self):
        # PR198-delta3: locked recheck caps concurrent merges at stock.
        self.variant_a.stock = 4
        self.variant_a.save(update_fields=["stock"])
        for _ in range(3):
            self._reset_lines()
            self._line(None, 2)
            payload = {
                "product_id": self.product.id,
                "variant_id": self.variant_a.id,
                "quantity": 1,
            }
            results = self._race(
                [
                    lambda client, payload=payload: client.post(
                        "/api/v1/store/cart/", payload, format="json"
                    ),
                    lambda client, payload=payload: client.post(
                        "/api/v1/store/cart/", payload, format="json"
                    ),
                    lambda client, payload=payload: client.post(
                        "/api/v1/store/cart/", payload, format="json"
                    ),
                ]
            )
            self.assertEqual(
                sorted(code for code, _ in results), [201, 201, 400], results
            )
            loser = next(entry for entry in results if entry[0] == 400)
            self.assertEqual(loser[1], "Not enough stock", results)
            self.assertEqual(self._lines(), [(self.variant_a.id, 4)])

    def test_patch_retarget_between_lookup_and_merge_lock(self):
        # PR198-delta4: PATCH retargets the merge line in the window;
        # locked variant governs, so the add mints its own A line.
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL for two-connection contention")
        self.variant_a.stock = 5
        self.variant_a.save(update_fields=["stock"])
        self.variant_b.stock = 1
        self.variant_b.save(update_fields=["stock"])
        for _ in range(3):
            self._reset_lines()
            item = self._line(self.variant_a, 2)
            original = cart_views._cart_available
            state = threading.local()
            window_open = threading.Event()

            def slow_available(
                product,
                variant,
                state=state,
                window_open=window_open,
                original=original,
            ):
                state.calls = getattr(state, "calls", 0) + 1
                if threading.current_thread().name == "writer" and state.calls == 2:
                    window_open.set()
                    time.sleep(0.4)
                return original(product, variant)

            outcome = {}

            def writer(outcome=outcome):
                close_old_connections()
                try:
                    client = APIClient()
                    client.force_authenticate(user=self.user)
                    with patch.object(cart_views, "_cart_available", slow_available):
                        response = client.post(
                            "/api/v1/store/cart/",
                            {
                                "product_id": self.product.id,
                                "variant_id": self.variant_a.id,
                                "quantity": 1,
                            },
                            format="json",
                        )
                    outcome["add"] = (response.status_code, response.data.get("error"))
                finally:
                    connection.close()

            thread = threading.Thread(target=writer, name="writer")
            thread.start()
            self.assertTrue(window_open.wait(timeout=10), "window never opened")
            client = APIClient()
            client.force_authenticate(user=self.user)
            patch_response = client.patch(
                f"/api/v1/store/cart/{item.id}/",
                {"quantity": 1, "variant_id": self.variant_b.id},
                format="json",
            )
            thread.join(timeout=30)
            close_old_connections()
            self.assertEqual(patch_response.status_code, 200, patch_response.data)
            self.assertEqual(outcome.get("add"), (201, None), outcome)
            self.assertEqual(
                self._lines(),
                [(self.variant_a.id, 1), (self.variant_b.id, 1)],
            )
