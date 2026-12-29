"""#108/#130 slice E pins: variant authority at sale.

Named invariants (literal oracles):
- charged price == displayed variant price per line; a tampered legacy
  price is ignored post-flip;
- multi-variant oversell race on two connections: last unit of variant
  B while A is stocked -> exactly one sale, loser 409 held-for-refund,
  no negative variant stock;
- cart add gates on the named variant and refuses foreign/retired rows;
- a direct legacy save mutation is refused, variant writes are fine;
- SALE movements are variant-keyed with the variant's ``stock_after``;
- a sole-variant (backfill-shaped) product runs the legacy flow
  end-to-end through its variant;
- a same-product mixed legacy+variant cart is refused deterministically,
  while a legacy line for one product beside a variant line for another
  checks out (the refusal scope is the product, #187-F7);
- ``safety_stock`` stays a product-level aggregate (flagged assumption).
"""

import threading
import time
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import razorpay
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, tag
from django.utils import timezone
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from common.money import to_minor_units
from common.testing import ApiTestCase
from orders import inventory as inventory_module
from orders.inventory import (
    StockUnavailable,
    commit_order_sale,
    lock_available_products,
    required_quantities,
)
from orders.models import Order, OrderItem
from products.models import Product, ProductVariant, StockMovement, StockReservation


def _line(product_id, variant_id, quantity):
    return SimpleNamespace(
        product_id=product_id, variant_id=variant_id, quantity=quantity
    )


@tag("orders")
class RequiredQuantitiesKeyedTests(ApiTestCase):
    def test_required_quantities_keyed_by_product_and_variant(self):
        lines = [
            _line(1, 10, 2),
            _line(1, 11, 3),
            _line(1, 10, 1),
            _line(2, None, 4),
        ]
        self.assertEqual(
            required_quantities(lines),
            {(1, 10): 3, (1, 11): 3, (2, None): 4},
        )


@tag("orders")
class VariantPricedCheckoutTests(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("buyer")
        _, self.token = self.api_login("buyer")
        self.product = self.make_product(name="Matrix Rose", price="10.00", stock=5)
        self.variant_a = self.product.variants.get()
        self.variant_b = self.make_variant(
            product=self.product,
            name="Large",
            sku="MR-LARGE",
            price="20.00",
            stock=5,
        )

    def _add_to_cart(self, variant, quantity=1):
        self.seed_session_cart([])
        return self.client.post(
            "/api/v1/store/cart/",
            {
                "product_id": self.product.id,
                "variant_id": variant.id,
                "quantity": quantity,
            },
            format="json",
        )

    def test_charged_price_is_the_bought_variants_displayed_price(self):
        # Tamper with the frozen legacy column (queryset update bypasses
        # the save guard exactly like a rogue writer would).
        Product.objects.filter(pk=self.product.pk).update(price=Decimal("99.00"))

        res = self.client.get(f"/api/v1/store/products/{self.product.slug}/")
        self.assertEqual(res.status_code, 200, res.data)
        displayed_b = next(
            row for row in res.data["variants"] if row["id"] == self.variant_b.id
        )
        self.assertEqual(displayed_b["price"], "20.00")

        add = self._add_to_cart(self.variant_b)
        self.assertEqual(add.status_code, 201, add.data)
        placed = self.checkout()
        self.assertEqual(placed.status_code, 201, placed.data)

        item = OrderItem.objects.get(order_id=placed.data["id"])
        self.assertEqual(item.variant_id, self.variant_b.id)
        self.assertEqual(item.price, Decimal("20.00"))
        self.assertEqual(item.sku, self.variant_b.sku)
        order = Order.objects.get(pk=placed.data["id"])
        self.assertEqual(order.total_amount, Decimal("20.00"))
        hold = order.stock_reservations.get()
        self.assertEqual(hold.variant_id, self.variant_b.id)
        self.assertEqual(hold.quantity, 1)

    def test_sole_variant_legacy_cart_runs_end_to_end_identical(self):
        # Backfill-shaped product: one sole variant, cart adds without
        # naming it -> resolves to the sole variant everywhere.
        product = self.make_product(name="Legacy Shape", price="30.00", stock=4)
        sole = product.variants.get()
        self.seed_session_cart([(product, 2)])

        placed = self.checkout()
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get(pk=placed.data["id"])
        item = order.items.get()
        self.assertEqual(item.variant_id, sole.id)
        self.assertEqual(item.price, Decimal("30.00"))
        # Legacy display snapshots are unchanged (the customer named no
        # variant); only the FK authority moved to the sole variant.
        self.assertEqual(item.sku, "")
        self.assertEqual(item.variant_name, "Legacy Shape")
        self.assertEqual(order.stock_reservations.get().variant_id, sole.id)

        self.razorpay_mock()
        self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        verified = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": "order_TEST0001",
                "razorpay_payment_id": "pay_TEST0001",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(verified.status_code, 200, verified.data)
        sole.refresh_from_db()
        product.refresh_from_db()
        self.assertEqual(sole.stock, 2)
        self.assertEqual(product.stock, 4)  # legacy column frozen
        movement = StockMovement.objects.get(reason=StockMovement.Reason.SALE)
        self.assertEqual(movement.variant_id, sole.id)
        self.assertEqual(movement.delta, -2)
        self.assertEqual(movement.stock_after, 2)
        self.assertEqual(
            order.stock_reservations.get().status, StockReservation.Status.CONVERTED
        )


@tag("orders")
class CartVariantGateTests(ApiTestCase):
    def setUp(self):
        self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(name="Gated Rose", price="10.00", stock=10)
        self.variant_a = self.product.variants.get()
        self.variant_a.stock = 5
        self.variant_a.save(update_fields=["stock"])
        self.variant_b = self.make_variant(
            product=self.product,
            name="Large",
            sku="GR-LARGE",
            price="20.00",
            stock=1,
        )
        self.seed_session_cart([])

    def test_add_gates_on_named_variant_not_aggregate(self):
        res = self.client.post(
            "/api/v1/store/cart/",
            {
                "product_id": self.product.id,
                "variant_id": self.variant_b.id,
                "quantity": 2,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Not enough stock")
        cart = Cart.objects.get(user__username="buyer")
        self.assertEqual(cart.items.count(), 0)

    def test_add_rejects_foreign_retired_and_unknown_variants_uniformly(self):
        other = self.make_product(name="Foreign Rose", price="10.00", stock=3)
        foreign = other.variants.get()
        retired = self.make_variant(
            product=self.product,
            name="Retired",
            sku="GR-RETIRED",
            price="5.00",
            stock=3,
            is_active=False,
        )
        for bad_id in (foreign.id, retired.id, 999999, "not-a-number"):
            res = self.client.post(
                "/api/v1/store/cart/",
                {"product_id": self.product.id, "variant_id": bad_id, "quantity": 1},
                format="json",
            )
            self.assertEqual(res.status_code, 404, res.data)
            self.assertEqual(res.data["error"], "Product not found")

    def test_readd_under_different_variant_creates_second_line(self):
        first = self.client.post(
            "/api/v1/store/cart/",
            {
                "product_id": self.product.id,
                "variant_id": self.variant_a.id,
                "quantity": 1,
            },
            format="json",
        )
        self.assertEqual(first.status_code, 201, first.data)
        res = self.client.post(
            "/api/v1/store/cart/",
            {
                "product_id": self.product.id,
                "variant_id": self.variant_b.id,
                "quantity": 1,
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            sorted((item["variant"], item["quantity"]) for item in res.data["items"]),
            [(self.variant_a.id, 1), (self.variant_b.id, 1)],
        )

    def test_patch_retargets_variant_and_gates_on_it(self):
        add = self.client.post(
            "/api/v1/store/cart/",
            {
                "product_id": self.product.id,
                "variant_id": self.variant_a.id,
                "quantity": 1,
            },
            format="json",
        )
        self.assertEqual(add.status_code, 201, add.data)
        item_id = add.data["items"][0]["id"]
        self.assertEqual(add.data["items"][0]["variant"], self.variant_a.id)

        patched = self.client.patch(
            f"/api/v1/store/cart/{item_id}/",
            {"quantity": 1, "variant_id": self.variant_b.id},
            format="json",
        )
        self.assertEqual(patched.status_code, 200, patched.data)
        self.assertEqual(patched.data["items"][0]["variant"], self.variant_b.id)

        too_many = self.client.patch(
            f"/api/v1/store/cart/{item_id}/",
            {"quantity": 2, "variant_id": self.variant_b.id},
            format="json",
        )
        self.assertEqual(too_many.status_code, 400, too_many.data)
        self.assertEqual(too_many.data["error"], "Not enough stock")


@tag("orders")
class MixedCartShapeTests(ApiTestCase):
    def setUp(self):
        self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(name="Shape Rose", price="10.00", stock=10)
        self.variant = self.product.variants.get()
        self.other = self.make_product(name="Shape Oud", price="20.00", stock=10)

    def _zero_variant_product(self, name="Legacy Shape Rose", price="15.00", stock=3):
        # A bare product row: no variant rows at all, so its line stays on
        # the legacy column path (price/stock), unlike make_product's
        # backfill-shaped sole variant.
        return Product.objects.create(
            name=name,
            description="d",
            price=Decimal(price),
            size=50,
            stock=stock,
            category="Floral",
        )

    def _account_cart(self):
        self.seed_session_cart([])
        return Cart.objects.get(user__username="buyer")

    def test_cross_product_zero_variant_and_variant_lines_checkout_together(self):
        # #187-F7: the stock/price authority is per product, so a legacy
        # line for one product must not refuse a variant line for another.
        cart = self._account_cart()
        legacy = self._zero_variant_product()
        sole = legacy.variants.create(name="Default", price=Decimal("15.00"), stock=3)
        CartItem.objects.create(cart=cart, product=legacy, quantity=2)
        CartItem.objects.create(
            cart=cart, product=self.product, variant=self.variant, quantity=1
        )

        placed = self.checkout()
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get(pk=placed.data["id"])
        legacy_item = order.items.get(product=legacy)
        self.assertEqual(legacy_item.variant_id, sole.id)
        self.assertEqual(legacy_item.price, Decimal("15.00"))
        self.assertEqual(legacy_item.sku, "")
        self.assertEqual(legacy_item.quantity, 2)
        variant_item = order.items.get(product=self.product)
        self.assertEqual(variant_item.variant_id, self.variant.id)
        self.assertEqual(variant_item.price, Decimal("10.00"))
        self.assertEqual(variant_item.quantity, 1)
        merchandise = sum(item.subtotal for item in order.items.all())
        self.assertEqual(merchandise, Decimal("40.00"))
        self.assertEqual(order.total_amount - order.shipping_amount, Decimal("40.00"))
        holds = {
            (hold.product_id, hold.variant_id): hold.quantity
            for hold in order.stock_reservations.all()
        }
        self.assertEqual(
            holds,
            {(legacy.id, sole.id): 2, (self.product.id, self.variant.id): 1},
        )
        # Checkout mints holds only; on-hand moves at capture.
        sole.refresh_from_db()
        self.variant.refresh_from_db()
        self.assertEqual(sole.stock, 3)
        self.assertEqual(self.variant.stock, 10)

    def test_cross_product_legacy_ats_still_gates_with_variant_line_present(self):
        # No oversell introduced by the wider scope: the legacy product's
        # own ATS (stock - safety_stock) still refuses its overdraw even
        # though the variant line beside it is fully available.
        cart = self._account_cart()
        legacy = self._zero_variant_product()
        legacy.variants.create(name="Default", price=Decimal("15.00"), stock=3)
        Product.objects.filter(pk=legacy.pk).update(safety_stock=2)
        CartItem.objects.create(cart=cart, product=legacy, quantity=2)
        CartItem.objects.create(
            cart=cart, product=self.product, variant=self.variant, quantity=1
        )

        placed = self.checkout()
        self.assertEqual(placed.status_code, 409, placed.data)
        self.assertEqual(
            placed.data["error"],
            "An item is no longer available in the requested quantity",
        )
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(StockReservation.objects.count(), 0)

    def test_mixed_lines_for_same_product_rejected_deterministically(self):
        cart = self._account_cart()
        # Same product: a named line and a legacy line for it. Both would
        # resolve to the sole variant and collide on one hold key.
        CartItem.objects.create(
            cart=cart, product=self.product, variant=self.variant, quantity=1
        )
        CartItem.objects.create(cart=cart, product=self.product, quantity=1)

        first = self.checkout()
        self.assertEqual(first.status_code, 400, first.data)
        self.assertEqual(
            first.data["error"],
            "Cart contains both variant-selected and legacy items; "
            "remove the legacy items to continue.",
        )
        second = self.checkout()
        self.assertEqual(second.status_code, 400, second.data)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(StockReservation.objects.count(), 0)

    def test_ambiguous_legacy_line_on_other_product_still_refused(self):
        # A legacy line that cannot resolve (multi-variant product) is a
        # genuine per-line refusal, not the cross-product shape: the
        # whole submitted cart is refused with the ambiguous body.
        cart = self._account_cart()
        self.make_variant(
            product=self.other,
            name="Large",
            sku="SO-LARGE",
            price="30.00",
            stock=5,
        )
        CartItem.objects.create(cart=cart, product=self.other, quantity=1)
        CartItem.objects.create(
            cart=cart, product=self.product, variant=self.variant, quantity=1
        )

        placed = self.checkout()
        self.assertEqual(placed.status_code, 400, placed.data)
        self.assertEqual(
            placed.data["error"],
            "An item in the cart does not name a variant; "
            "remove and re-add it to continue.",
        )
        self.assertEqual(Order.objects.count(), 0)

    def test_pure_legacy_multi_variant_line_is_ambiguous(self):
        self.make_variant(
            product=self.product,
            name="Large",
            sku="SR-LARGE",
            price="20.00",
            stock=5,
        )
        cart = Cart.objects.create(user=User.objects.get(username="buyer"))
        CartItem.objects.create(cart=cart, product=self.product, quantity=1)

        placed = self.checkout()
        self.assertEqual(placed.status_code, 400, placed.data)
        self.assertEqual(
            placed.data["error"],
            "An item in the cart does not name a variant; "
            "remove and re-add it to continue.",
        )
        self.assertEqual(Order.objects.count(), 0)


@tag("orders")
class SafetyStockAggregateTests(ApiTestCase):
    def setUp(self):
        self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(name="Guarded Rose", price="10.00", stock=11)
        self.variant_a = self.product.variants.get()
        self.variant_a.stock = 10
        self.variant_a.save(update_fields=["stock"])
        self.variant_b = self.make_variant(
            product=self.product,
            name="Large",
            sku="GRD-LARGE",
            price="20.00",
            stock=1,
        )
        Product.objects.filter(pk=self.product.pk).update(safety_stock=5)

    def _checkout_variant(self, variant, quantity):
        self.seed_session_cart([])
        cart = Cart.objects.get(user__username="buyer")
        cart.items.all().delete()
        CartItem.objects.create(
            cart=cart, product=self.product, variant=variant, quantity=quantity
        )
        return self.checkout()

    def test_safety_stock_is_aggregate_not_per_variant(self):
        # B's last unit may sell: aggregate raw 11 - safety 5 = 6 >= 1,
        # even though B alone (1) is below the safety figure. The legacy
        # column is tampered to 1 so only variant authority can pass.
        Product.objects.filter(pk=self.product.pk).update(stock=1)
        placed = self._checkout_variant(self.variant_b, 1)
        self.assertEqual(placed.status_code, 201, placed.data)

    def test_aggregate_safety_refuses_overdraw(self):
        # A alone holds 10, but aggregate availability is 11 - 5 = 6.
        # The legacy column claims 20, which must not widen availability.
        Product.objects.filter(pk=self.product.pk).update(stock=20)
        placed = self._checkout_variant(self.variant_a, 7)
        self.assertEqual(placed.status_code, 409, placed.data)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(StockReservation.objects.count(), 0)


@tag("orders")
class AdjustStockVariantTests(ApiTestCase):
    def setUp(self):
        self.admin = self.make_staff()
        self.product = self.make_product(name="Adjust Rose", price="10.00", stock=4)
        self.variant = self.product.variants.get()
        self.other = self.make_variant(
            product=self.product,
            name="Large",
            sku="AR-LARGE",
            price="20.00",
            stock=2,
        )

    def test_multi_variant_adjust_requires_explicit_variant(self):
        with self.assertRaises(ValueError):
            self.product.adjust_stock(
                self.admin, 3, StockMovement.Reason.RESTOCK, "ambiguous"
            )
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_explicit_variant_adjust_lands_variant_keyed_movement(self):
        self.product.adjust_stock(
            self.admin,
            3,
            StockMovement.Reason.RESTOCK,
            "targeted",
            variant=self.other,
        )
        self.other.refresh_from_db()
        self.assertEqual(self.other.stock, 5)
        movement = StockMovement.objects.get()
        self.assertEqual(movement.variant_id, self.other.id)
        self.assertEqual(movement.stock_after, 5)
        self.assertEqual(movement.delta, 3)

    def test_sole_variant_adjust_resolves_without_argument(self):
        sole_product = self.make_product(name="Sole Adjust", price="10.00", stock=4)
        sole = sole_product.variants.get()
        sole_product.adjust_stock(
            self.admin, -1, StockMovement.Reason.DAMAGE, "one gone"
        )
        sole.refresh_from_db()
        self.assertEqual(sole.stock, 3)
        movement = StockMovement.objects.get(product=sole_product)
        self.assertEqual(movement.variant_id, sole.id)
        self.assertEqual(movement.stock_after, 3)

    def test_rest_adjust_requires_variant_on_multi_variant_product(self):
        self.api_login("staff")
        refused = self.client.post(
            "/api/v1/store/products/inventory/adjustments/",
            {"product_id": self.product.id, "delta": 3, "reason": "restock"},
            format="json",
        )
        self.assertEqual(refused.status_code, 400, refused.data)
        self.assertIn("explicit variant", refused.data["error"])

        accepted = self.client.post(
            "/api/v1/store/products/inventory/adjustments/",
            {
                "product_id": self.product.id,
                "variant_id": self.other.id,
                "delta": 3,
                "reason": "restock",
            },
            format="json",
        )
        self.assertEqual(accepted.status_code, 201, accepted.data)
        self.other.refresh_from_db()
        self.assertEqual(self.other.stock, 5)


@tag("orders")
class InventoryLockPinTests(ApiTestCase):
    """Exact-value pins for lock_available_products branches."""

    def _rival_hold(self, product, quantity, variant=None):
        user = self.make_user(
            f"rival-{product.pk}-{variant.pk if variant else 0}-{quantity}"
        )
        order = Order.objects.create(
            user=user,
            full_name="Rival Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("10.00"),
        )
        return StockReservation.objects.create(
            product=product,
            variant=variant,
            order=order,
            owner=user,
            quantity=quantity,
            expires_at=timezone.now() + timedelta(seconds=900),
        )

    def test_missing_product_and_foreign_variant_report_zero_available(self):
        product = self.make_product(name="Lock Rose", price="10.00", stock=5)
        other = self.make_product(name="Lock Oud", price="10.00", stock=5)
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products([_line(999999, None, 2)])
        self.assertEqual(caught.exception.product_id, 999999)
        self.assertEqual(caught.exception.available, 0)

        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products([_line(product.id, other.variants.get().id, 1)])
        self.assertEqual(caught.exception.product_id, product.id)
        self.assertEqual(caught.exception.available, 0)

    def test_ambiguous_legacy_line_reports_best_single_variant_available(self):
        # Pre-flip legacy allocation (Devin #3): demand above every
        # single covering variant is refused with the best figure.
        product = self.make_product(name="Lock Matrix", price="10.00", stock=5)
        self.make_variant(product=product, name="Second", price="20.00", stock=5)
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products([_line(product.id, None, 6)])
        self.assertEqual(caught.exception.product_id, product.id)
        self.assertEqual(caught.exception.requested, 6)
        self.assertEqual(caught.exception.available, 5)

    def test_rival_hold_narrows_variant_availability_exactly(self):
        product = self.make_product(name="Held Rose", price="10.00", stock=3)
        sole = product.variants.get()
        self._rival_hold(product, 2, variant=sole)
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products([_line(product.id, sole.id, 2)])
        self.assertEqual(caught.exception.requested, 2)
        self.assertEqual(caught.exception.available, 1)

    def test_legacy_hold_attributes_to_sole_variant(self):
        product = self.make_product(name="Legacy Held", price="10.00", stock=3)
        sole = product.variants.get()
        self._rival_hold(product, 2, variant=None)
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products([_line(product.id, sole.id, 2)])
        self.assertEqual(caught.exception.available, 1)

    def test_inactive_demanded_variant_does_not_inherit_legacy_null_hold(self):
        """A NULL hold belongs to the sole ACTIVE variant, never to a retired
        row the aggregate then counts twice (short ATS -> false 409 held)."""
        product = self.make_product(name="Retired Held", price="10.00", stock=10)
        active = product.variants.get()
        active.stock = 5
        active.save(update_fields=["stock"])
        retired = self.make_variant(
            product=product, name="Retired", price="10.00", stock=5, is_active=False
        )
        self._rival_hold(product, 3, variant=None)
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products([_line(product.id, retired.id, 6)])
        self.assertEqual(caught.exception.requested, 6)
        self.assertEqual(caught.exception.available, 5)

    def test_multi_variant_legacy_hold_narrows_aggregate_only(self):
        product = self.make_product(name="Agg Rose", price="10.00", stock=20)
        variant_a = product.variants.get()
        variant_a.stock = 10
        variant_a.save(update_fields=["stock"])
        self.make_variant(product=product, name="Second", price="10.00", stock=10)
        Product.objects.filter(pk=product.pk).update(safety_stock=5)
        self._rival_hold(product, 16, variant=None)
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products([_line(product.id, variant_a.id, 1)])
        self.assertEqual(caught.exception.requested, 1)
        self.assertEqual(caught.exception.available, -1)

    def test_safety_boundary_exact_total_passes(self):
        product = self.make_product(name="Boundary Rose", price="10.00", stock=11)
        variant_a = product.variants.get()
        variant_a.stock = 6
        variant_a.save(update_fields=["stock"])
        variant_b = self.make_variant(
            product=product, name="Second", price="10.00", stock=5
        )
        Product.objects.filter(pk=product.pk).update(safety_stock=5)
        locked_products, _resolved = lock_available_products(
            [_line(product.id, variant_a.id, 3), _line(product.id, variant_b.id, 3)]
        )
        self.assertIn(product.id, locked_products)

    def test_inactive_demanded_variant_counts_in_aggregate(self):
        product = self.make_product(name="Retired B", price="10.00", stock=12)
        variant_a = product.variants.get()
        variant_a.stock = 2
        variant_a.save(update_fields=["stock"])
        variant_b = self.make_variant(
            product=product, name="Retired", price="10.00", stock=10, is_active=False
        )
        Product.objects.filter(pk=product.pk).update(safety_stock=5)
        locked_products, _resolved = lock_available_products(
            [_line(product.id, variant_b.id, 6)]
        )
        self.assertIn(product.id, locked_products)

    def test_bare_product_legacy_ats_is_exact(self):
        bare = Product.objects.create(
            name="Bare Lock",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=3,
            category="Floral",
            safety_stock=1,
        )
        self._rival_hold(bare, 1, variant=None)
        # stock 3 - hold 1 - safety 1 = 1 available.
        lock_available_products([_line(bare.id, None, 1)])
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products([_line(bare.id, None, 2)])
        self.assertEqual(caught.exception.available, 1)

    def test_passing_legacy_group_does_not_skip_other_products(self):
        bare = Product.objects.create(
            name="Bare First",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=5,
            category="Floral",
        )
        variant_product = self.make_product(name="Second Fails", price="10.00", stock=0)
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products(
                [
                    _line(bare.id, None, 1),
                    _line(variant_product.id, variant_product.variants.get().id, 1),
                ]
            )
        self.assertEqual(caught.exception.product_id, variant_product.id)

    def test_bare_product_without_holds_ats_is_exact(self):
        bare = Product.objects.create(
            name="Bare No Holds",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=3,
            category="Floral",
            safety_stock=1,
        )
        # No hold rows at all: available = 3 - 0 - 1 = 2 exactly.
        lock_available_products([_line(bare.id, None, 2)])
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products([_line(bare.id, None, 3)])
        self.assertEqual(caught.exception.available, 2)

    def test_second_variant_line_is_still_checked_after_aggregate(self):
        product = self.make_product(name="Two Lines", price="10.00", stock=5)
        variant_a = product.variants.get()
        variant_b = self.make_variant(
            product=product, name="Empty", price="10.00", stock=0
        )
        # A passes (and runs the aggregate gate); B must still be checked.
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products(
                [_line(product.id, variant_a.id, 1), _line(product.id, variant_b.id, 1)]
            )
        self.assertEqual(caught.exception.requested, 1)
        self.assertEqual(caught.exception.available, 0)

    def test_first_failing_product_by_id_wins(self):
        lower = self.make_product(name="AAA Low", price="10.00", stock=0)
        higher = self.make_product(name="ZZZ High", price="10.00", stock=0)
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products(
                [
                    _line(higher.id, higher.variants.get().id, 1),
                    _line(lower.id, lower.variants.get().id, 1),
                ]
            )
        self.assertEqual(caught.exception.product_id, lower.id)


@tag("orders")
class AvailableToSellAgreementTests(ApiTestCase):
    """One attribution rule for the two public ATS readers.

    A variant hold belongs to its variant row; a NULL-variant hold belongs
    to the sole ACTIVE variant when there is exactly one, else to the
    product aggregate; a retired variant's hold reserves nothing sellable.
    """

    _counter = 0

    def _hold(self, product, quantity, variant=None):
        type(self)._counter += 1
        suffix = type(self)._counter
        user = self.make_user(f"ats-{suffix}")
        order = Order.objects.create(
            user=user,
            full_name="ATS Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("10.00"),
        )
        return StockReservation.objects.create(
            product=product,
            variant=variant,
            order=order,
            owner=user,
            quantity=quantity,
            expires_at=timezone.now() + timedelta(seconds=900),
        )

    def test_null_hold_matrix_agrees_between_product_and_variant_ats(self):
        for active_count in (0, 1, 2):
            for retired_present in (False, True):
                for null_hold in (0, 3):
                    with self.subTest(
                        active=active_count, retired=retired_present, null=null_hold
                    ):
                        product = self.make_product(
                            name=f"M{active_count}{retired_present}{null_hold}",
                            price="10.00",
                            stock=0,
                        )
                        sole = product.variants.get()
                        sole.stock = 5
                        sole.save(update_fields=["stock"])
                        for index in range(active_count - 1):
                            self.make_variant(
                                product=product,
                                name=f"Active{index}",
                                price="10.00",
                                stock=4,
                            )
                        if active_count == 0:
                            sole.is_active = False
                            sole.save(update_fields=["is_active"])
                        if retired_present:
                            self.make_variant(
                                product=product,
                                name="Retired",
                                price="1.00",
                                stock=7,
                                is_active=False,
                            )
                        if null_hold:
                            self._hold(product, null_hold, None)

                        active = list(product.variants.filter(is_active=True))
                        self.assertEqual(
                            product.available_to_sell(),
                            sum(v.stock for v in active) - null_hold,
                        )
                        for variant in product.variants.all():
                            attributed = (
                                null_hold
                                if variant.is_active and len(active) == 1
                                else 0
                            )
                            self.assertEqual(
                                variant.available_to_sell(),
                                variant.stock - attributed,
                                (variant.name, active_count),
                            )
                        variant_sum = sum(v.available_to_sell() for v in active)
                        if len(active) != 1:
                            variant_sum -= null_hold
                        self.assertEqual(product.available_to_sell(), variant_sum)

    def test_retired_variant_hold_does_not_narrow_the_active_pool(self):
        product = self.make_product(name="Retired Hold", price="10.00", stock=10)
        active = product.variants.get()
        active.stock = 5
        active.save(update_fields=["stock"])
        retired = self.make_variant(
            product=product, name="Retired", price="1.00", stock=7, is_active=False
        )
        self._hold(product, 4, retired)
        self.assertEqual(product.available_to_sell(), 5)
        self.assertEqual(active.available_to_sell(), 5)
        self.assertEqual(retired.available_to_sell(), 3)


@tag("orders")
class LegacyCommitPinTests(ApiTestCase):
    def test_bare_product_commit_decrements_legacy_column(self):
        product = Product.objects.create(
            name="Bare Commit",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=5,
            category="Floral",
        )
        user = self.make_user("bare-buyer")
        order = Order.objects.create(
            user=user,
            full_name="Bare Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("20.00"),
        )
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=Decimal("10.00"),
            quantity=2,
            subtotal=Decimal("20.00"),
        )
        commit_order_sale(order)
        product.refresh_from_db()
        self.assertEqual(product.stock, 3)
        movement = StockMovement.objects.get(reason=StockMovement.Reason.SALE)
        self.assertIsNone(movement.variant_id)
        self.assertEqual(movement.delta, -2)
        self.assertEqual(movement.stock_after, 3)


def _captured_payment_fetch(payment_id, timeout=None):
    suffix = payment_id.removeprefix("pay_")
    gateway_order_id = suffix if suffix.startswith("order_") else f"order_{suffix}"
    order = Order.objects.get(razorpay_order_id=gateway_order_id)
    return {
        "id": payment_id,
        "order_id": gateway_order_id,
        "amount": to_minor_units(order.total_amount, order.currency),
        "currency": order.currency,
        "status": "captured",
    }


@tag("e2e")
class VariantOversellRaceTests(TransactionTestCase):
    """Two connections race the last unit of variant B while A is stocked.

    Both checkouts legitimately hold B (stock 2 at reservation time);
    on-hand B then drops to the winner's unit and the loser's hold
    lapses, so the capture-time variant lock decides: exactly one sale,
    the loser binds held-for-refund with its hold released.
    """

    def setUp(self):
        cache.clear()
        self.product = Product.objects.create(
            name="Race Matrix",
            description="Variant B is the contended unit.",
            price=Decimal("10.00"),
            size=50,
            stock=7,
            category="Floral",
        )
        self.variant_a = ProductVariant.objects.create(
            product=self.product,
            name="Small",
            sku="RM-A",
            price=Decimal("10.00"),
            stock=5,
        )
        self.variant_b = ProductVariant.objects.create(
            product=self.product,
            name="Large",
            sku="RM-B",
            price=Decimal("20.00"),
            stock=2,
        )
        self.clients = {}
        self.order_ids = {}
        for name in ("alice", "bob"):
            user = User.objects.create_user(
                username=name,
                email=f"{name}@example.com",
                password="S3cure-Passphrase!",
            )
            cart = Cart.objects.create(user=user)
            CartItem.objects.create(
                cart=cart, product=self.product, variant=self.variant_b, quantity=1
            )
            client = APIClient()
            client.force_authenticate(user=user)
            self.clients[name] = client

    def _checkout(self, client):
        return client.post(
            "/api/v1/store/orders/checkout/",
            {
                "full_name": "Race Buyer",
                "phone": "9876543210",
                "address": "12 Rose Lane",
                "city": "Mumbai",
                "state": "Maharashtra",
                "pincode": "400001",
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY="variant-oversell-checkout",
        )

    def test_last_unit_of_variant_b_produces_exactly_one_sale(self):
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL row-lock contention")

        for name, client in self.clients.items():
            res = self._checkout(client)
            self.assertEqual(res.status_code, 201, res.data)
            self.order_ids[name] = res.data["id"]
        self.assertEqual(Order.objects.count(), 2)

        # Bob's hold lapses and B's on-hand drops to alice's unit; A stays 5.
        StockReservation.objects.filter(order_id=self.order_ids["bob"]).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        ProductVariant.objects.filter(pk=self.variant_b.pk).update(stock=1)

        gateway_ids = {"alice": "order_VRACE_A", "bob": "order_VRACE_B"}
        with mock.patch.object(razorpay, "Client") as client_cls:
            gateway = client_cls.return_value
            gateway.order.create.side_effect = [
                {"id": gateway_ids[name]} for name in ("alice", "bob")
            ]
            gateway.utility.verify_payment_signature.return_value = None
            gateway.payment.fetch.side_effect = _captured_payment_fetch
            for name, client in self.clients.items():
                intent = client.post(
                    "/api/v1/store/orders/payment/",
                    {"order_id": self.order_ids[name]},
                    format="json",
                )
                self.assertEqual(intent.status_code, 200, intent.data)

            barrier = threading.Barrier(2)
            results = {}
            results_lock = threading.Lock()

            def attempt(name, client):
                close_old_connections()
                try:
                    barrier.wait(timeout=10)
                    suffix = {"alice": "A", "bob": "B"}[name]
                    response = client.post(
                        "/api/v1/store/orders/payment/verify/",
                        {
                            "order_id": self.order_ids[name],
                            "razorpay_order_id": gateway_ids[name],
                            "razorpay_payment_id": f"pay_VRACE_{suffix}",
                            "razorpay_signature": "sig",
                        },
                        format="json",
                    )
                    entry = (response.status_code, dict(response.data))
                except Exception as exc:  # noqa: BLE001 - surfaced below
                    entry = ("error", repr(exc))
                finally:
                    close_old_connections()
                with results_lock:
                    results[name] = entry

            threads = [
                threading.Thread(target=attempt, args=(name, client))
                for name, client in self.clients.items()
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            self.assertFalse(
                [t for t in threads if t.is_alive()], "a verify thread hung"
            )

        statuses = {name: entry[0] for name, entry in results.items()}
        self.assertEqual(set(statuses.values()), {200, 409}, results)
        winner = next(name for name, code in statuses.items() if code == 200)
        loser = next(name for name, code in statuses.items() if code == 409)
        self.assertEqual(
            results[loser][1]["error"],
            "An item is no longer available in the requested quantity",
        )

        self.variant_a.refresh_from_db()
        self.variant_b.refresh_from_db()
        self.assertEqual(self.variant_b.stock, 0)
        self.assertEqual(self.variant_a.stock, 5)

        winner_order = Order.objects.get(id=self.order_ids[winner])
        loser_order = Order.objects.get(id=self.order_ids[loser])
        self.assertEqual(winner_order.status, "confirmed")
        self.assertEqual(
            winner_order.stock_reservations.get().status,
            StockReservation.Status.CONVERTED,
        )
        # Loser: held-for-refund shape (#162), hold released, no sale.
        self.assertEqual(loser_order.status, "pending")
        self.assertEqual(loser_order.payment_status, "captured")
        self.assertEqual(
            loser_order.stock_reservations.get().status,
            StockReservation.Status.RELEASED,
        )
        sale_movements = StockMovement.objects.filter(reason=StockMovement.Reason.SALE)
        self.assertEqual(sale_movements.count(), 1)
        movement = sale_movements.get()
        self.assertEqual(movement.variant_id, self.variant_b.id)
        self.assertEqual(movement.delta, -1)
        self.assertEqual(movement.stock_after, 0)

    def test_sale_and_sign_in_merge_do_not_deadlock(self):
        """The real merge_session_cart_into_user_cart against the real sale.

        The sale pauses at its linked-cart clear; the merge then adopts a
        variant onto the target line (FK KEY SHARE) while holding the
        cart-item row. If the sale already holds the product/variant locks,
        the two form an ABBA cycle and the merge -- with no retry -- 500s on
        sign-in. With one lock order (cart items before product/variant) the
        merge finishes first and neither path errors.
        """
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL row-lock contention")
        from cart.services import merge_session_cart_into_user_cart

        user = User.objects.create_user(
            username="merge-race",
            email="merge-race@example.com",
            password="S3cure-Passphrase!",
        )
        order = Order.objects.create(
            user=user,
            full_name="Merge Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("10.00"),
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            variant=self.variant_a,
            price=Decimal("10.00"),
            quantity=1,
            subtotal=Decimal("10.00"),
        )
        target = Cart.objects.create(user=user)
        target.order = order
        target.save(update_fields=["order"])
        CartItem.objects.create(
            cart=target, product=self.product, variant=None, quantity=1
        )
        session_key = "merge-race-session"
        source = Cart.objects.create(session_id=session_key)
        CartItem.objects.create(
            cart=source, product=self.product, variant=self.variant_b, quantity=1
        )
        request = SimpleNamespace(
            user=user, session=SimpleNamespace(session_key=session_key)
        )

        sale_ready = threading.Event()
        release_sale = threading.Event()
        errors = {}
        real_consume = inventory_module.consume_sold_lines

        def paused_consume(*args, **kwargs):
            sale_ready.set()
            release_sale.wait(timeout=15)
            return real_consume(*args, **kwargs)

        def sale_side():
            close_old_connections()
            try:
                with mock.patch.object(
                    inventory_module, "consume_sold_lines", paused_consume
                ):
                    commit_order_sale(order)
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors["sale"] = repr(exc)
            finally:
                close_old_connections()

        def merge_side():
            close_old_connections()
            try:
                merge_session_cart_into_user_cart(request, user)
            except Exception as exc:  # noqa: BLE001 - surfaced below
                errors["merge"] = repr(exc)
            finally:
                close_old_connections()

        sale_thread = threading.Thread(target=sale_side)
        merge_thread = threading.Thread(target=merge_side)
        sale_thread.start()
        self.assertTrue(
            sale_ready.wait(timeout=15), "sale never reached its cart clear"
        )
        merge_thread.start()
        # Release once the merge is done (consistent order) or observed
        # blocked on a lock (the cycle), never on a sleep.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and merge_thread.is_alive():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock'"
                )
                if cursor.fetchone()[0]:
                    break
            time.sleep(0.01)
        release_sale.set()
        sale_thread.join(timeout=30)
        merge_thread.join(timeout=30)
        self.assertFalse(
            sale_thread.is_alive() or merge_thread.is_alive(), "a thread hung"
        )
        deadlocked = any(
            "deadlock" in message.lower() or "40P01" in message
            for message in errors.values()
        )
        self.assertFalse(deadlocked, f"REAL sale/merge deadlock: {errors}")
        self.assertEqual(errors, {})
        self.variant_a.refresh_from_db()
        self.assertEqual(self.variant_a.stock, 4)
        # The merge relabelled the line to the variant this order did not buy.
        self.assertEqual(
            list(
                CartItem.objects.filter(cart=target).values_list(
                    "variant_id", "quantity"
                )
            ),
            [(self.variant_b.id, 2)],
        )


@tag("orders")
class MutationPinRound2Tests(ApiTestCase):
    """Round-2 pins from the mutmut survivor classification (slice E)."""

    def test_second_product_checked_after_first_product_aggregate(self):
        # #187 C4: the first product must pass ONLY under variant
        # authority, so a legacy (product-column) lock refuses it first
        # and cannot reach the second product. Literal oracle: variants
        # 5+5, safety 5 (product aggregate, subtracted once) -> demand
        # 2+3=5 fits exactly; the tampered legacy column (stock 1) would
        # offer 1-5=-4. The second product's sole variant holds 0.
        first = self.make_product(name="First Lines", price="10.00", stock=5)
        variant_a = first.variants.get()
        variant_b = self.make_variant(
            product=first, name="Second", price="10.00", stock=5
        )
        Product.objects.filter(pk=first.pk).update(stock=1, safety_stock=5)
        second = self.make_product(name="Second Fails", price="10.00", stock=0)
        with self.assertRaises(StockUnavailable) as caught:
            lock_available_products(
                [
                    _line(first.id, variant_a.id, 2),
                    _line(first.id, variant_b.id, 3),
                    _line(second.id, second.variants.get().id, 1),
                ]
            )
        self.assertEqual(caught.exception.product_id, second.id)
        self.assertEqual(caught.exception.requested, 1)
        self.assertEqual(caught.exception.available, 0)

    def test_bare_product_checkout_is_refused(self):
        bare = Product.objects.create(
            name="Bare Checkout",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=5,
            category="Floral",
        )
        self.make_user("buyer")
        self.api_login("buyer")
        self.seed_session_cart([])
        cart = Cart.objects.get(user__username="buyer")
        CartItem.objects.create(cart=cart, product=bare, quantity=1)
        placed = self.checkout()
        self.assertEqual(placed.status_code, 400, placed.data)
        self.assertFalse(OrderItem.objects.exists())

    def test_order_lines_distinguish_variants_and_are_order_independent(self):
        from orders.checkout.replay import _order_lines

        a = _line(1, 10, 1)
        b = _line(1, 20, 1)
        self.assertEqual(_order_lines([a, b]), _order_lines([b, a]))
        self.assertNotEqual(_order_lines([a]), _order_lines([b]))
        # Tie-breaks must be total: same variant across products, and a
        # legacy (None) line beside variant 1 of the same product.
        c = _line(2, 10, 1)
        self.assertEqual(_order_lines([a, c]), _order_lines([c, a]))
        d = _line(1, None, 1)
        e = _line(1, 1, 1)
        self.assertEqual(_order_lines([d, e]), _order_lines([e, d]))

    def test_snapshot_items_fallback_resolves_sole_variant(self):
        from orders.checkout.writer import snapshot_order_items

        product = self.make_product(name="Fallback Rose", price="10.00", stock=5)
        sole = product.variants.get()
        buyer = self.make_user("fallback-buyer")
        order = Order.objects.create(
            user=buyer,
            full_name="Fallback Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("10.00"),
        )
        cart = Cart.objects.create(user=buyer)
        item = CartItem.objects.create(cart=cart, product=product, quantity=1)
        snapshot_order_items(order, [item], {item.id: Decimal("10.00")})
        snapped = order.items.get()
        self.assertEqual(snapped.variant_id, sole.id)

    def test_restock_opt_in_refused_at_exactly_one_unit(self):
        product = self.make_product(name="One Left", price="10.00", stock=1)
        res = self.client.post(
            f"/api/v1/store/products/{product.slug}/restock-notifications/",
            {"email": "guest@example.com"},
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(
            res.data["error"], "Product is in stock; no restock notification needed."
        )

    def test_sellable_stock_and_health_read_variants(self):
        product = self.make_product(name="Health Rose", price="10.00", stock=10)
        product.variants.update(stock=6)
        self.assertEqual(product.sellable_stock(), 6)
        self.assertEqual(product.stock_health, "ok")
        product.variants.update(stock=5)
        self.assertEqual(product.stock_health, "low")

    def test_variant_available_to_sell_pins(self):
        product = self.make_product(name="ATS Rose", price="10.00", stock=5)
        sole = product.variants.get()
        buyer = self.make_user("ats-buyer")
        order = Order.objects.create(
            user=buyer,
            full_name="ATS Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("10.00"),
        )
        expires = timezone.now() + timedelta(seconds=900)
        StockReservation.objects.create(
            product=product,
            variant=None,
            order=order,
            owner=buyer,
            quantity=2,
            expires_at=expires,
        )
        # Sole variant: the legacy hold attributes to it.
        self.assertEqual(sole.available_to_sell(), 3)
        self.assertEqual(sole.available_to_sell(exclude_order=order), 5)
        self.assertEqual(sole.available_to_sell(at=expires - timedelta(seconds=1)), 3)
        self.assertEqual(sole.available_to_sell(at=expires + timedelta(seconds=1)), 5)

        second = self.make_variant(
            product=product, name="Second", price="10.00", stock=4
        )
        # Multi-variant: the legacy hold no longer attributes per-variant.
        self.assertEqual(second.available_to_sell(), 4)
        self.assertEqual(sole.available_to_sell(), 5)

    def test_adjust_stock_exact_messages_and_zero_boundary(self):
        product = self.make_product(name="Msg Rose", price="10.00", stock=2)
        sole = product.variants.get()
        other_product = self.make_product(name="Msg Oud", price="10.00", stock=2)
        foreign = other_product.variants.get()
        admin_user = self.make_staff()

        with self.assertRaises(ValueError) as caught:
            product.adjust_stock(
                admin_user, 1, StockMovement.Reason.RESTOCK, "x", variant=foreign
            )
        self.assertEqual(
            str(caught.exception),
            f"Msg Rose: variant {foreign.pk} does not belong to this product.",
        )

        self.make_variant(product=product, name="Second", price="10.00", stock=1)
        with self.assertRaises(ValueError) as caught:
            product.adjust_stock(admin_user, 1, StockMovement.Reason.RESTOCK, "x")
        self.assertEqual(
            str(caught.exception),
            "Msg Rose: adjustment requires an explicit variant; "
            "the product has 2 variants.",
        )

        with self.assertRaises(ValueError) as caught:
            product.adjust_stock(
                admin_user, -5, StockMovement.Reason.DAMAGE, "x", variant=sole
            )
        self.assertEqual(
            str(caught.exception),
            "Msg Rose (Default): adjustment of -5 would push stock "
            "below zero (current: 2).",
        )

        # Exactly to zero is allowed, with the default empty note.
        product.adjust_stock(admin_user, -2, StockMovement.Reason.DAMAGE, variant=sole)
        sole.refresh_from_db()
        self.assertEqual(sole.stock, 0)
        movement = StockMovement.objects.get(product=product, delta=-2)
        self.assertEqual(movement.note, "")

        # An actor without is_authenticated records no creator.
        product.adjust_stock(
            SimpleNamespace(), 1, StockMovement.Reason.RESTOCK, "anon", variant=sole
        )
        anon_movement = StockMovement.objects.get(product=product, delta=1)
        self.assertIsNone(anon_movement.created_by)

    def test_adjust_stock_legacy_message_and_zero_boundary(self):
        bare = Product.objects.create(
            name="Bare Msg",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=2,
            category="Floral",
        )
        with self.assertRaises(ValueError) as caught:
            bare.adjust_stock(None, -5, StockMovement.Reason.DAMAGE, "x")
        self.assertEqual(
            str(caught.exception),
            "Bare Msg: adjustment of -5 would push stock below zero (current: 2).",
        )
        bare.adjust_stock(SimpleNamespace(), -2, StockMovement.Reason.DAMAGE, "x")
        bare.refresh_from_db()
        self.assertEqual(bare.stock, 0)
        movement = StockMovement.objects.get(product=bare, delta=-2)
        self.assertIsNone(movement.created_by)

    def test_rest_adjust_unknown_variant_is_exact_404(self):
        self.make_staff()
        self.api_login("staff")
        product = self.make_product(name="Adj 404", price="10.00", stock=2)
        res = self.client.post(
            "/api/v1/store/products/inventory/adjustments/",
            {
                "product_id": product.id,
                "variant_id": 999999,
                "delta": 1,
                "reason": "restock",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Variant not found")

    def test_staff_price_patch_audit_records_variant_change(self):
        from common.models import AuditEvent

        self.make_staff()
        self.api_login("staff")
        product = self.make_product(name="Audit Rose", price="499.99", stock=10)
        before = product.variants.get().price
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {"variants": [{"name": "Default", "price": "511.00"}]},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["price"], "511.00")
        after = product.variants.get().price
        self.assertEqual((before, after), (Decimal("499.99"), Decimal("511.00")))
        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.CATALOGUE_UPDATED
        )
        self.assertEqual(event.actor.username, "staff")
        self.assertEqual(event.source, AuditEvent.Source.API)
        self.assertEqual(event.detail["action"], "updated")
        self.assertEqual(event.detail["object_id"], str(product.pk))
        self.assertEqual(event.detail["object_repr"], "Audit Rose")
        self.assertEqual(
            event.detail["changes"],
            [
                {
                    "field": "variant:Default.price",
                    "before": "499.99",
                    "after": "511.00",
                }
            ],
        )

    def test_staff_price_patch_audit_uses_variant_before_price_when_divergent(self):
        from common.models import AuditEvent

        self.make_staff()
        self.api_login("staff")
        product = self.make_product(name="Audit Divergent", price="499.99", stock=10)
        self.update_variants(product, price=Decimal("450.00"))
        before = product.variants.get().price
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {"variants": [{"name": "Default", "price": "511.00"}]},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["price"], "511.00")
        product.refresh_from_db()
        variant = product.variants.get()
        self.assertEqual(
            (before, variant.price), (Decimal("450.00"), Decimal("511.00"))
        )
        # The legacy product column is not the price authority: it stays put.
        self.assertEqual(product.price, Decimal("499.99"))
        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.CATALOGUE_UPDATED
        )
        self.assertEqual(event.actor.username, "staff")
        self.assertEqual(event.source, AuditEvent.Source.API)
        self.assertEqual(event.detail["object_id"], str(product.pk))
        self.assertEqual(event.detail["object_repr"], "Audit Divergent")
        self.assertEqual(
            event.detail["changes"],
            [
                {
                    "field": "variant:Default.price",
                    "before": "450.00",
                    "after": "511.00",
                }
            ],
        )

    def test_staff_price_patch_on_multi_variant_product_is_refused(self):
        # #187 F3: was a 200 silent no-op (price stayed at the derived
        # minimum); now the ambiguous product-level price refuses 400
        # and every stored price is byte-identical.
        self.make_staff()
        self.api_login("staff")
        product = self.make_product(name="Audit Matrix", price="30.00", stock=10)
        self.make_variant(product=product, name="Second", price="20.00", stock=5)
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {"price": "111.00"},
            format="json",
        )
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn("price", res.data["details"])
        product.refresh_from_db()
        self.assertEqual(product.price, Decimal("30.00"))
        self.assertEqual(
            {
                variant.name: variant.price
                for variant in product.variants.order_by("name")
            },
            {"Default": Decimal("30.00"), "Second": Decimal("20.00")},
        )

    def test_name_only_patch_leaves_sole_variant_price(self):
        self.make_staff()
        self.api_login("staff")
        product = self.make_product(name="Name Only", price="30.00", stock=10)
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {"name": "Renamed Only"},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(product.variants.get().price, Decimal("30.00"))


@tag("orders")
class CartReaddPinTests(ApiTestCase):
    def setUp(self):
        self.make_user("buyer")
        self.api_login("buyer")
        self.product = self.make_product(name="Readd Rose", price="10.00", stock=10)
        self.variant_a = self.product.variants.get()
        self.variant_b = self.make_variant(
            product=self.product,
            name="Large",
            sku="RR-LARGE",
            price="20.00",
            stock=2,
        )
        self.seed_session_cart([])
        self.cart = Cart.objects.get(user__username="buyer")

    def _post(self, quantity, variant_id_marker="omit"):
        payload = {"product_id": self.product.id, "quantity": quantity}
        if variant_id_marker != "omit":
            payload["variant_id"] = variant_id_marker
        return self.client.post("/api/v1/store/cart/", payload, format="json")

    def test_empty_variant_id_is_an_omitted_legacy_add(self):
        res = self._post(1, "")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertIsNone(res.data["items"][0]["variant"])

    def test_readd_to_exact_variant_stock_succeeds(self):
        first = self._post(1, self.variant_b.id)
        self.assertEqual(first.status_code, 201, first.data)
        second = self._post(1, self.variant_b.id)
        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(second.data["items"][0]["quantity"], 2)

    def test_readd_without_variant_gates_on_existing_line_variant(self):
        self.variant_a.stock = 1
        self.variant_a.save(update_fields=["stock"])
        first = self._post(1, self.variant_a.id)
        self.assertEqual(first.status_code, 201, first.data)
        res = self._post(1)
        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Not enough stock")
        item = self.cart.items.get()
        self.assertEqual(item.variant_id, self.variant_a.id)
        self.assertEqual(item.quantity, 1)

    def test_readd_explicit_variant_adopts_onto_legacy_line(self):
        CartItem.objects.create(cart=self.cart, product=self.product, quantity=1)
        res = self._post(1, self.variant_b.id)
        self.assertEqual(res.status_code, 201, res.data)
        item = self.cart.items.get()
        item.refresh_from_db()
        self.assertEqual(item.variant_id, self.variant_b.id)
        self.assertEqual(item.quantity, 2)

    def test_empty_variant_id_on_existing_variant_line_keeps_it(self):
        add = self._post(1, self.variant_b.id)
        self.assertEqual(add.status_code, 201, add.data)
        res = self._post(1, "")
        self.assertEqual(res.status_code, 201, res.data)
        item = self.cart.items.get()
        item.refresh_from_db()
        self.assertEqual(item.variant_id, self.variant_b.id)
        self.assertEqual(item.quantity, 2)

    def test_successful_readd_without_variant_keeps_existing_variant(self):
        first = self._post(1, self.variant_b.id)
        self.assertEqual(first.status_code, 201, first.data)
        res = self._post(1)
        self.assertEqual(res.status_code, 201, res.data)
        item = self.cart.items.get()
        item.refresh_from_db()
        self.assertEqual(item.variant_id, self.variant_b.id)
        self.assertEqual(item.quantity, 2)

    def test_patch_quantity_only_keeps_variant(self):
        add = self._post(1, self.variant_b.id)
        self.assertEqual(add.status_code, 201, add.data)
        item_id = add.data["items"][0]["id"]
        patched = self.client.patch(
            f"/api/v1/store/cart/{item_id}/", {"quantity": 2}, format="json"
        )
        self.assertEqual(patched.status_code, 200, patched.data)
        self.assertEqual(patched.data["items"][0]["variant"], self.variant_b.id)

    # task: PR174-delta2
    # A retained variant retired after the add is refused by checkout
    # (``_cart_line_variant_unavailable``); the cart mutation must answer
    # the same uniform 404 instead of succeeding.
    def _retire(self, variant):
        variant.is_active = False
        variant.save(update_fields=["is_active"])

    def test_patch_quantity_only_refuses_retired_retained_variant(self):
        add = self._post(1, self.variant_b.id)
        self.assertEqual(add.status_code, 201, add.data)
        item_id = add.data["items"][0]["id"]
        self._retire(self.variant_b)
        res = self.client.patch(
            f"/api/v1/store/cart/{item_id}/", {"quantity": 2}, format="json"
        )
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Product not found")
        item = self.cart.items.get()
        self.assertEqual(item.quantity, 1)

    def test_readd_without_variant_refuses_retired_retained_variant(self):
        add = self._post(1, self.variant_b.id)
        self.assertEqual(add.status_code, 201, add.data)
        self._retire(self.variant_b)
        res = self._post(1)
        self.assertEqual(res.status_code, 404, res.data)
        self.assertEqual(res.data["error"], "Product not found")
        item = self.cart.items.get()
        self.assertEqual(item.quantity, 1)

    def test_patch_quantity_only_active_retained_variant_still_succeeds(self):
        add = self._post(1, self.variant_b.id)
        self.assertEqual(add.status_code, 201, add.data)
        item_id = add.data["items"][0]["id"]
        res = self.client.patch(
            f"/api/v1/store/cart/{item_id}/", {"quantity": 2}, format="json"
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.cart.items.get().quantity, 2)


@tag("orders")
class MergeVariantPinTests(ApiTestCase):
    def _carts(self):
        source = Cart.objects.create(session_id="merge-source")
        target = Cart.objects.create(session_id="merge-target")
        return source, target

    def test_merge_keeps_different_variant_line_separate(self):
        from cart.services import _merge_items

        product = self.make_product(name="Merge Matrix", price="10.00", stock=10)
        variant_a = product.variants.get()
        variant_a.stock = 3
        variant_a.save(update_fields=["stock"])
        variant_b = self.make_variant(
            product=product, name="Large", sku="MM-LARGE", price="20.00", stock=9
        )
        source, target = self._carts()
        CartItem.objects.create(
            cart=source, product=product, variant=variant_a, quantity=2
        )
        CartItem.objects.create(
            cart=target, product=product, variant=variant_b, quantity=1
        )
        _merge_items(source, target)
        self.assertEqual(target.items.count(), 2)
        self.assertEqual(
            sorted((item.variant_id, item.quantity) for item in target.items.all()),
            [(variant_a.id, 2), (variant_b.id, 1)],
        )

    def test_merge_caps_at_existing_variant_stock(self):
        from cart.services import _merge_items

        product = self.make_product(name="Merge Cap", price="10.00", stock=10)
        sole = product.variants.get()
        sole.stock = 2
        sole.save(update_fields=["stock"])
        source, target = self._carts()
        CartItem.objects.create(cart=source, product=product, variant=sole, quantity=2)
        CartItem.objects.create(cart=target, product=product, variant=sole, quantity=2)
        _merge_items(source, target)
        self.assertEqual(target.items.get().quantity, 2)

    def test_merge_new_variant_line_caps_at_source_variant_stock(self):
        from cart.services import _merge_items

        product = self.make_product(name="Merge New", price="10.00", stock=10)
        sole = product.variants.get()
        sole.stock = 1
        sole.save(update_fields=["stock"])
        source, target = self._carts()
        CartItem.objects.create(cart=source, product=product, variant=sole, quantity=2)
        _merge_items(source, target)
        item = target.items.get()
        self.assertEqual(item.variant_id, sole.id)
        self.assertEqual(item.quantity, 1)

    def test_merge_adopts_variant_onto_legacy_target_line(self):
        from cart.services import _merge_items

        product = self.make_product(name="Merge Adopt", price="10.00", stock=10)
        sole = product.variants.get()
        source, target = self._carts()
        CartItem.objects.create(cart=source, product=product, variant=sole, quantity=1)
        CartItem.objects.create(cart=target, product=product, quantity=1)
        _merge_items(source, target)
        item = target.items.get()
        item.refresh_from_db()
        self.assertEqual(item.variant_id, sole.id)
        self.assertEqual(item.quantity, 2)


@tag("orders")
class ExpireVariantPinTests(ApiTestCase):
    def _expired_hold(self, product, variant, quantity=1):
        user = self.make_user(f"exp-{product.pk}-{variant.pk if variant else 0}")
        order = Order.objects.create(
            user=user,
            full_name="Expire Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("10.00"),
        )
        return StockReservation.objects.create(
            product=product,
            variant=variant,
            order=order,
            owner=user,
            quantity=quantity,
            expires_at=timezone.now() - timedelta(seconds=1),
        )

    def test_expire_variant_hold_lands_variant_keyed_movement(self):
        from django.core.management import call_command

        product = self.make_product(name="Expire Rose", price="10.00", stock=7)
        sole = product.variants.get()
        self._expired_hold(product, sole)
        call_command("expire_reservations", verbosity=0)
        movement = StockMovement.objects.get(product=product)
        self.assertEqual(movement.variant_id, sole.id)
        self.assertEqual(movement.stock_after, sole.stock)
        self.assertEqual(movement.delta, 0)

    def test_expire_legacy_hold_attributes_to_the_sole_variant(self):
        """A NULL hold on a sole-variant product is that variant's hold: the
        release movement records its live stock, not the frozen product column."""
        from django.core.management import call_command

        product = self.make_product(name="Expire Legacy", price="10.00", stock=7)
        sole = product.variants.get()
        sole.stock = 5
        sole.save(update_fields=["stock"])
        self._expired_hold(product, None)
        call_command("expire_reservations", verbosity=0)
        movement = StockMovement.objects.get(product=product)
        self.assertEqual(movement.variant_id, sole.id)
        self.assertEqual(movement.stock_after, sole.stock)
        self.assertEqual(movement.stock_after, 5)
        self.assertNotEqual(movement.stock_after, product.stock)

    def test_expire_legacy_hold_on_multi_variant_product_stays_unkeyed(self):
        """Ambiguous NULL hold (several active variants) keeps the aggregate
        attribution: no single variant owns it, so the product column stands."""
        from django.core.management import call_command

        product = self.make_product(name="Expire Ambiguous", price="10.00", stock=7)
        self.make_variant(
            product=product, name="Second", sku="EA-SECOND", price="10.00", stock=2
        )
        self._expired_hold(product, None)
        call_command("expire_reservations", verbosity=0)
        movement = StockMovement.objects.get(product=product)
        self.assertIsNone(movement.variant_id)
        self.assertEqual(movement.stock_after, product.stock)

    def test_expire_processes_products_in_id_order(self):
        from django.core.management import call_command

        low = Product.objects.create(
            name="Expire Low",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=1,
            category="Floral",
        )
        high = self.make_product(name="Expire High", price="10.00", stock=1)
        high_variant = high.variants.get()
        low_variant = ProductVariant.objects.create(
            product=low, name="Only", sku="EL-ONLY", price=Decimal("10.00"), stock=1
        )
        self._expired_hold(high, high_variant)
        self._expired_hold(low, low_variant)
        call_command("expire_reservations", verbosity=0)
        order = list(
            StockMovement.objects.filter(delta=0)
            .order_by("id")
            .values_list("product_id", flat=True)
        )
        self.assertEqual(order, [low.id, high.id])


@tag("orders")
class DevinFixPinTests(ApiTestCase):
    """Pins for the Devin review fixes on PR #174."""

    def test_verify_succeeds_for_restocked_variant_with_frozen_legacy_zero(self):
        self.make_user("buyer")
        self.api_login("buyer")
        product = self.make_product(name="Restocked", price="10.00", stock=0)
        product.variants.update(stock=5)
        self.seed_session_cart([(product, 1)])
        placed = self.checkout()
        self.assertEqual(placed.status_code, 201, placed.data)
        order = Order.objects.get(pk=placed.data["id"])
        self.razorpay_mock()
        self.client.post(
            "/api/v1/store/orders/payment/", {"order_id": order.id}, format="json"
        )
        verified = self.client.post(
            "/api/v1/store/orders/payment/verify/",
            {
                "order_id": order.id,
                "razorpay_order_id": "order_TEST0001",
                "razorpay_payment_id": "pay_TEST0001",
                "razorpay_signature": "sig",
            },
            format="json",
        )
        self.assertEqual(verified.status_code, 200, verified.data)
        self.assertEqual(product.variants.get().stock, 4)
        product.refresh_from_db()
        self.assertEqual(product.stock, 0)

    def test_scan_charges_resolved_variant_not_newly_activated_sibling(self):
        from unittest.mock import patch as mock_patch

        from orders.checkout import cart_lines as checkout_cart_lines

        self.make_user("buyer")
        self.api_login("buyer")
        product = self.make_product(name="Sibling Price", price="50.00", stock=5)
        sibling = self.make_variant(
            product=product, name="Cheap", price="30.00", stock=5, is_active=False
        )
        self.seed_session_cart([])
        cart = Cart.objects.get(user__username="buyer")
        CartItem.objects.create(cart=cart, product=product, quantity=1)
        original = checkout_cart_lines.public_unit_price

        def activating(product_arg, variant=None):
            sibling.is_active = True
            sibling.save(update_fields=["is_active"])
            return original(product_arg, variant)

        with mock_patch.object(checkout_cart_lines, "public_unit_price", activating):
            placed = self.checkout()
        self.assertEqual(placed.status_code, 201, placed.data)
        item = OrderItem.objects.get(order_id=placed.data["id"])
        self.assertEqual(item.price, Decimal("50.00"))

    def test_preflip_legacy_order_allocates_to_first_covering_variant(self):
        product = self.make_product(name="Preflip Matrix", price="10.00", stock=6)
        variant_a = product.variants.get()
        variant_a.stock = 1
        variant_a.save(update_fields=["stock"])
        variant_b = self.make_variant(
            product=product, name="Large", price="10.00", stock=5
        )
        buyer = self.make_user("preflip-buyer")
        order = Order.objects.create(
            user=buyer,
            full_name="Preflip Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("20.00"),
        )
        OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=Decimal("10.00"),
            quantity=2,
            subtotal=Decimal("20.00"),
        )
        StockReservation.objects.create(
            product=product,
            variant=None,
            order=order,
            owner=buyer,
            quantity=2,
            expires_at=timezone.now() + timedelta(seconds=900),
        )
        commit_order_sale(order)
        variant_a.refresh_from_db()
        variant_b.refresh_from_db()
        self.assertEqual(variant_a.stock, 1)
        self.assertEqual(variant_b.stock, 3)
        movement = StockMovement.objects.get(reason=StockMovement.Reason.SALE)
        self.assertEqual(movement.variant_id, variant_b.id)
        self.assertEqual(movement.stock_after, 3)

    def test_catalogue_redistribution_without_inventory_permission_is_403(self):
        from django.contrib.auth.models import Group

        from common.roles import ROLE_CATALOGUE

        product = self.make_product(name="Gate Matrix", price="10.00", stock=10)
        variant_a = product.variants.get()
        variant_a.stock = 5
        variant_a.save(update_fields=["stock"])
        self.make_variant(product=product, name="Large", price="10.00", stock=5)
        payload = {
            "variants": [
                {"name": "Default", "price": "10.00", "stock": 8},
                {"name": "Large", "price": "10.00", "stock": 2},
            ]
        }
        catalogue_user = self.make_user("catalogue-only")
        catalogue_user.groups.add(Group.objects.get_or_create(name=ROLE_CATALOGUE)[0])
        catalogue_user.is_staff = True
        catalogue_user.save(update_fields=["is_staff"])
        self.api_login("catalogue-only")
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/", payload, format="json"
        )
        self.assertEqual(res.status_code, 403, res.data)
        variant_a.refresh_from_db()
        self.assertEqual(variant_a.stock, 5)

    def test_put_with_nested_replacement_succeeds_and_audits(self):
        from django.contrib.admin.models import LogEntry

        from common.models import AuditEvent

        self.make_staff()
        self.api_login("staff")
        product = self.make_product(name="Put Replace", price="10.00", stock=3)
        res = self.client.put(
            f"/api/v1/store/products/{product.slug}/",
            {
                "name": "Put Replace",
                "description": "d",
                "category": "Floral",
                "variants": [{"name": "Default", "price": "12.00", "stock": 3}],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["price"], "12.00")
        self.assertEqual(product.variants.get().price, Decimal("12.00"))
        product.refresh_from_db()
        # The legacy product columns are inert defaults, never moved by the PUT.
        self.assertEqual(product.price, Decimal("10.00"))
        self.assertEqual(product.stock, 3)
        event = AuditEvent.objects.get(
            event_type=AuditEvent.EventType.CATALOGUE_UPDATED
        )
        self.assertEqual(event.actor.username, "staff")
        self.assertEqual(event.source, AuditEvent.Source.API)
        self.assertEqual(event.detail["object_id"], str(product.pk))
        self.assertEqual(
            event.detail["changes"],
            [
                {
                    "field": "description",
                    "before": "A fragrance with rose and musk notes.",
                    "after": "d",
                },
                {
                    "field": "variant:Default.price",
                    "before": "10.00",
                    "after": "12.00",
                },
            ],
        )
        entry = LogEntry.objects.get()
        self.assertEqual(entry.object_id, str(product.pk))
        self.assertEqual(entry.action_flag, 2)
        self.assertEqual(entry.change_message, "Updated via API.")

    def test_nested_edit_preserves_cart_line_and_retires_referenced(self):
        self.make_staff()
        self.api_login("staff")
        product = self.make_product(name="Keep Cart", price="10.00", stock=10)
        variant_b = self.make_variant(
            product=product, name="Large", price="20.00", stock=5
        )
        self.make_user("cart-keeper")
        self.api_login("cart-keeper")
        self.seed_session_cart([])
        cart = Cart.objects.get(user__username="cart-keeper")
        CartItem.objects.create(
            cart=cart, product=product, variant=variant_b, quantity=1
        )
        self.api_login("staff")
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {
                "variants": [
                    {"name": "Default", "price": "10.00", "stock": 10},
                    {"name": "Large", "price": "25.00", "stock": 5},
                ]
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(cart.items.count(), 1)
        variant_b.refresh_from_db()
        self.assertEqual(variant_b.price, Decimal("25.00"))
        # Omitting the referenced variant retires it instead of deleting.
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {"variants": [{"name": "Default", "price": "10.00", "stock": 10}]},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        variant_b.refresh_from_db()
        self.assertIs(variant_b.is_active, False)
        self.assertEqual(cart.items.count(), 1)

    def test_adjust_crossing_is_aggregate_not_per_variant(self):
        from django.core import mail

        from products.models import RestockNotification

        admin_user = self.make_staff()
        buyer = self.make_user("agg-buyer")
        product = self.make_product(name="Agg Cross", price="10.00", stock=1)
        variant_a = product.variants.get()
        variant_b = self.make_variant(
            product=product, name="Second", price="10.00", stock=1
        )
        stamped = timezone.now()
        note = RestockNotification.objects.create(
            user=buyer, product=product, active=True, notified_at=stamped
        )
        product.adjust_stock(
            admin_user, -1, StockMovement.Reason.DAMAGE, "a out", variant=variant_a
        )
        note.refresh_from_db()
        self.assertEqual(note.notified_at, stamped)
        product.adjust_stock(
            admin_user, -1, StockMovement.Reason.DAMAGE, "b out", variant=variant_b
        )
        note.refresh_from_db()
        self.assertIsNone(note.notified_at)
        # Inactive variant restock crosses nothing.
        RestockNotification.objects.filter(pk=note.pk).update(notified_at=stamped)
        inactive = self.make_variant(
            product=product, name="Dormant", price="10.00", stock=0, is_active=False
        )
        with self.captureOnCommitCallbacks(execute=True):
            product.adjust_stock(
                admin_user, 3, StockMovement.Reason.RESTOCK, "dormant", variant=inactive
            )
        self.assertEqual(mail.outbox, [])
        note.refresh_from_db()
        self.assertEqual(note.notified_at, stamped)

    def test_first_variant_addition_ledgers_opening_balance(self):
        self.make_staff()
        self.api_login("staff")
        bare = Product.objects.create(
            name="First Variant",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=10,
            category="Floral",
        )
        res = self.client.patch(
            f"/api/v1/store/products/{bare.slug}/",
            {"variants": [{"name": "Default", "price": "10.00", "stock": 10}]},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(bare.variants.get().stock, 10)
        # Under strict variant authority a variant-less product has zero
        # sellable stock, so adding its first variant at 10 is an opening
        # restock of +10, not a legacy baseline carried across silently.
        movement = StockMovement.objects.get(product=bare)
        self.assertIsNone(movement.variant_id)
        self.assertEqual(movement.delta, 10)
        self.assertEqual(movement.stock_after, 10)
        self.assertEqual(movement.reason, StockMovement.Reason.CORRECTION)
        self.assertEqual(movement.note, "catalogue variant replacement")
        bare.refresh_from_db()
        self.assertEqual(bare.restock_cycle, 1)
        self.assertEqual(bare.stock, 10)

    def test_price_only_nested_patch_omits_stock_without_phantom_movement(self):
        self.make_staff()
        self.api_login("staff")
        product = self.make_product(name="Phantom Guard", price="10.00", stock=3)
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {"variants": [{"name": "Default", "price": "12.00"}]},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        sole = product.variants.get()
        sole.refresh_from_db()
        self.assertEqual(sole.stock, 3)
        self.assertEqual(sole.price, Decimal("12.00"))
        self.assertEqual(StockMovement.objects.count(), 0)

    def test_price_patch_routes_to_sole_active_despite_retired_row(self):
        self.make_staff()
        self.api_login("staff")
        product = self.make_product(name="Retired Blocks", price="10.00", stock=3)
        self.make_variant(
            product=product, name="Retired", price="99.00", stock=2, is_active=False
        )
        rejected = self.client.patch(
            f"/api/v1/store/products/{product.slug}/", {"price": "15.00"}, format="json"
        )
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertEqual(
            rejected.data["details"]["price"],
            ["This field is not accepted on the product; set it on a variant."],
        )
        self.assertEqual(product.variants.get(name="Default").price, Decimal("10.00"))
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {
                "variants": [
                    {"name": "Default", "price": "15.00"},
                    {"name": "Retired"},
                ]
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["price"], "15.00")
        self.assertEqual(product.variants.get(name="Default").price, Decimal("15.00"))
        retired = product.variants.get(name="Retired")
        self.assertEqual(retired.price, Decimal("99.00"))
        self.assertIs(retired.is_active, False)

    def test_allocated_variant_is_persisted_on_the_line(self):
        product = self.make_product(name="Pack Matrix", price="10.00", stock=6)
        variant_a = product.variants.get()
        variant_a.stock = 1
        variant_a.save(update_fields=["stock"])
        variant_b = self.make_variant(
            product=product, name="Large", price="10.00", stock=5
        )
        buyer = self.make_user("pack-buyer")
        order = Order.objects.create(
            user=buyer,
            full_name="Pack Buyer",
            phone="9876543210",
            address="1 Test Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("20.00"),
        )
        item = OrderItem.objects.create(
            order=order,
            product=product,
            product_name=product.name,
            price=Decimal("10.00"),
            quantity=2,
            subtotal=Decimal("20.00"),
        )
        commit_order_sale(order)
        item.refresh_from_db()
        self.assertEqual(item.variant_id, variant_b.id)
        self.assertEqual(item.sku, variant_b.sku)

    def test_sellable_queryset_uses_variants_not_frozen_legacy(self):
        from ops.services import sellable_queryset

        product = self.make_product(name="Ops Sellable", price="10.00", stock=10)
        product.variants.update(stock=0)
        row = sellable_queryset().get(pk=product.pk)
        self.assertEqual(row.sellable, 0)
        bare = Product.objects.create(
            name="Ops Bare",
            description="d",
            price=Decimal("10.00"),
            size=50,
            stock=4,
            category="Floral",
        )
        self.assertEqual(sellable_queryset().get(pk=bare.pk).sellable, 4)
        dormant = self.make_product(name="Ops Dormant", price="10.00", stock=9)
        self.update_variants(dormant, is_active=False)
        self.assertEqual(sellable_queryset().get(pk=dormant.pk).sellable, 0)


@tag("orders")
class AdjustCrossingPinTests(ApiTestCase):
    """Boundary pins for adjust_stock's back-in-stock crossing logic."""

    def setUp(self):
        self.admin = self.make_staff()
        self.buyer = self.make_user("crossing-buyer")

    def _armed_product(self, stock, notified_at=None):
        from products.models import RestockNotification

        product = self.make_product(name=f"Cross {stock}", price="10.00", stock=stock)
        sole = product.variants.get()
        sole.stock = stock
        sole.save(update_fields=["stock"])
        note = RestockNotification.objects.create(
            user=self.buyer, product=product, active=True, notified_at=notified_at
        )
        return product, sole, note

    def _adjust(self, product, delta):
        with self.captureOnCommitCallbacks(execute=True):
            product.adjust_stock(
                self.admin, delta, StockMovement.Reason.RESTOCK, "crossing"
            )

    def test_zero_delta_at_zero_stock_notifies_nobody(self):
        from django.core import mail

        product, _sole, _note = self._armed_product(0)
        self._adjust(product, 0)
        self.assertEqual(mail.outbox, [])

    def test_restock_to_exactly_one_notifies(self):
        from django.core import mail

        from common import notifications

        product, _sole, _note = self._armed_product(0)
        self._adjust(product, 1)
        # Durable enqueue in the write path; mail lands at drain (#241).
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_restock_from_one_does_not_notify(self):
        from django.core import mail

        product, _sole, _note = self._armed_product(1)
        self._adjust(product, 1)
        self.assertEqual(mail.outbox, [])

    def test_restock_while_stocked_neither_notifies_nor_rearms(self):
        from django.core import mail

        stamped = timezone.now()
        product, _sole, note = self._armed_product(5, notified_at=stamped)
        self._adjust(product, 1)
        self.assertEqual(mail.outbox, [])
        note.refresh_from_db()
        self.assertEqual(note.notified_at, stamped)

    def test_zero_delta_at_zero_keeps_stamp(self):
        stamped = timezone.now()
        product, _sole, note = self._armed_product(0, notified_at=stamped)
        self._adjust(product, 0)
        note.refresh_from_db()
        self.assertEqual(note.notified_at, stamped)

    def test_sellout_from_exactly_one_rearms(self):
        stamped = timezone.now()
        product, _sole, note = self._armed_product(1, notified_at=stamped)
        self._adjust(product, -1)
        note.refresh_from_db()
        self.assertIsNone(note.notified_at)


@tag("orders")
class VariantReplacementCrossingTests(ApiTestCase):
    def setUp(self):
        self.make_staff()
        self.api_login("staff")
        self.buyer = self.make_user("cross-buyer")

    def test_replacement_restock_to_one_notifies_opt_in(self):
        from products.models import RestockNotification

        product = self.make_product(name="Crossing Rose", price="10.00", stock=0)
        RestockNotification.objects.create(
            user=self.buyer, product=product, active=True, notified_at=None
        )
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.patch(
                f"/api/v1/store/products/{product.slug}/",
                {"variants": [{"name": "Default", "price": "10.00", "stock": 1}]},
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.data)
        from django.core import mail

        from common import notifications

        # Durable enqueue in the write path; mail lands at drain (#241).
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(notifications.drain_notifications().sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        movement = StockMovement.objects.get(product=product)
        self.assertEqual(movement.note, "catalogue variant replacement")
        self.assertEqual(movement.delta, 1)
        self.assertEqual(movement.stock_after, 1)

    def test_replacement_in_stock_neither_notifies_nor_rearms(self):
        from django.core import mail

        from products.models import RestockNotification

        product = self.make_product(name="Crossing Steady", price="10.00", stock=3)
        stamped = timezone.now()
        note = RestockNotification.objects.create(
            user=self.buyer, product=product, active=True, notified_at=stamped
        )
        # task: PR174-delta2
        # Execute on_commit callbacks: otherwise a wrongly registered restock
        # fan-out would be invisible to the empty-outbox assertion below.
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.patch(
                f"/api/v1/store/products/{product.slug}/",
                {"variants": [{"name": "Default", "price": "10.00", "stock": 5}]},
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(mail.outbox, [])
        note.refresh_from_db()
        self.assertEqual(note.notified_at, stamped)

    def test_replacement_one_to_three_does_not_notify(self):
        from django.core import mail

        from products.models import RestockNotification

        product = self.make_product(name="Crossing One", price="10.00", stock=1)
        RestockNotification.objects.create(
            user=self.buyer, product=product, active=True, notified_at=None
        )
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.patch(
                f"/api/v1/store/products/{product.slug}/",
                {"variants": [{"name": "Default", "price": "10.00", "stock": 3}]},
                format="json",
            )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(mail.outbox, [])

    def test_replacement_sellout_from_one_rearms_opt_in(self):
        from products.models import RestockNotification

        product = self.make_product(name="Crossing One Out", price="10.00", stock=1)
        stamped = timezone.now()
        note = RestockNotification.objects.create(
            user=self.buyer, product=product, active=True, notified_at=stamped
        )
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {"variants": [{"name": "Default", "price": "10.00", "stock": 0}]},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        note.refresh_from_db()
        self.assertIsNone(note.notified_at)

    def test_replacement_actor_without_auth_attr_records_no_creator(self):
        from products.serializers import _ProductWriteSerializer

        product = self.make_product(name="Crossing Actor", price="10.00", stock=3)
        serializer = _ProductWriteSerializer(
            context={"request": SimpleNamespace(user=SimpleNamespace())}
        )
        serializer._replace_variants(
            product,
            [
                {
                    "name": "Default",
                    "price": Decimal("10.00"),
                    "stock": 5,
                    "is_active": True,
                }
            ],
        )
        movement = StockMovement.objects.get(product=product)
        self.assertIsNone(movement.created_by)

    def test_replacement_sellout_rearms_opt_in(self):
        from products.models import RestockNotification

        product = self.make_product(name="Crossing Out", price="10.00", stock=3)
        stamped = timezone.now()
        note = RestockNotification.objects.create(
            user=self.buyer, product=product, active=True, notified_at=stamped
        )
        res = self.client.patch(
            f"/api/v1/store/products/{product.slug}/",
            {"variants": [{"name": "Default", "price": "10.00", "stock": 0}]},
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.data)
        note.refresh_from_db()
        self.assertIsNone(note.notified_at)
