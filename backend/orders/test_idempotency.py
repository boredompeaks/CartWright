from decimal import Decimal

from django.db import IntegrityError
from django.test import override_settings, tag

from common.models import AuditEvent
from common.testing import ApiTestCase
from orders.models import Order, OrderItem


class IdempotencyTestBase(ApiTestCase):
    def setUp(self):
        self.buyer = self.make_user("buyer")
        _, self.token = self.api_login("buyer")
        self.product = self.make_product(name="Rose Aurum", price="500.00", stock=10)
        self.seed_session_cart([(self.product, 2)])

    def keyed_checkout(self, key=None, client=None, **overrides):
        target = client or self.client
        extra = {}
        if key is not None:
            extra["HTTP_IDEMPOTENCY_KEY"] = key
        return target.post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(**overrides),
            format="json",
            **extra,
        )

    def direct_keyless_checkout(self, **overrides):
        """Mint a legacy keyless candidate via the internal entry point.

        The HTTP entry refuses keyless requests (#122 C3), but the internal
        placement helpers keep their None branches for direct callers; this
        drives ``place_order(request, None)`` the way such a caller would.
        """
        from types import SimpleNamespace

        from orders.checkout.placement import place_order

        request = SimpleNamespace(
            user=self.buyer,
            data=self.checkout_payload(**overrides),
            headers={},
            session={},
        )
        return place_order(request, None)

    def second_session(self):
        client = self.fresh_client()
        self.api_login("buyer", client=client)
        self.seed_session_cart([(self.product, 2)], client=client)
        return client

    def raw_order(self, key=None, user=None):
        return Order.objects.create(
            user=user or self.buyer,
            full_name="R",
            phone="1",
            address="a",
            city="c",
            state="s",
            pincode="1",
            total_amount=Decimal("10.00"),
            idempotency_key=key,
        )


@tag("orders")
class IdempotencyBindingTests(IdempotencyTestBase):
    def test_keyed_submit_creates_order_bound_to_the_key(self):
        res = self.keyed_checkout(key="checkout-retry-001")

        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(id=res.data["id"])
        self.assertEqual(order.idempotency_key, "checkout-retry-001")
        self.assertEqual(res.data["order_number"], order.order_number)

    def test_missing_header_is_refused_400_and_creates_no_order(self):
        # #122 C3: no key, no payable order. Posted raw because the shared
        # checkout() helper now always mints a key.
        res = self.keyed_checkout()

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Idempotency-Key header is required")
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_CREATED
            ).count(),
            0,
        )

    def test_blank_header_is_refused_400_and_creates_no_order(self):
        res = self.keyed_checkout(key="   ")

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Idempotency-Key header is required")
        self.assertEqual(Order.objects.count(), 0)

    def test_max_length_key_is_accepted(self):
        res = self.keyed_checkout(key="k" * 128)

        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(
            Order.objects.get(id=res.data["id"]).idempotency_key, "k" * 128
        )

    def test_oversized_key_rejected_400_without_side_effects(self):
        res = self.keyed_checkout(key="k" * 129)

        self.assertEqual(res.status_code, 400, res.data)
        self.assertEqual(res.data["error"], "Idempotency-Key is too long")
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_CREATED
            ).count(),
            0,
        )

    def test_failed_keyed_submit_binds_nothing_and_key_stays_reusable(self):
        """A submission that never reaches creation must not burn the key, so the retry can still bind it."""
        bad = self.keyed_checkout(key="checkout-retry-001", phone="")
        self.assertEqual(bad.status_code, 400, bad.data)
        self.assertEqual(Order.objects.count(), 0)

        good = self.keyed_checkout(key="checkout-retry-001")

        self.assertEqual(good.status_code, 201, good.data)
        self.assertEqual(
            Order.objects.get(id=good.data["id"]).idempotency_key,
            "checkout-retry-001",
        )


@tag("orders")
class IdempotencyReplayTests(IdempotencyTestBase):
    def test_keyed_replay_with_drifted_payload_returns_original_order(self):
        first = self.keyed_checkout(key="checkout-retry-001")
        self.assertEqual(first.status_code, 201, first.data)

        replay = self.keyed_checkout(key="checkout-retry-001", city="Pune")

        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], first.data["id"])
        self.assertEqual(replay.data["order_number"], first.data["order_number"])
        self.assertEqual(replay.data["total_amount"], first.data["total_amount"])
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(OrderItem.objects.count(), 1)
        self.assertEqual(
            AuditEvent.objects.filter(
                event_type=AuditEvent.EventType.ORDER_CREATED
            ).count(),
            1,
        )

    def test_keyed_replay_across_sessions_returns_original_order(self):
        first = self.keyed_checkout(key="checkout-retry-001")
        self.assertEqual(first.status_code, 201, first.data)
        other_session = self.second_session()

        replay = self.keyed_checkout(key="checkout-retry-001", client=other_session)

        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], first.data["id"])
        self.assertEqual(Order.objects.count(), 1)

    def test_keyed_replay_survives_dedup_window_expiry(self):
        first = self.keyed_checkout(key="checkout-retry-001")
        self.assertEqual(first.status_code, 201, first.data)

        with override_settings(CHECKOUT_DEDUP_WINDOW_SECONDS=0):
            replay = self.keyed_checkout(key="checkout-retry-001")

        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], first.data["id"])
        self.assertEqual(Order.objects.count(), 1)

    def test_keyed_replay_after_settlement_returns_original_order(self):
        first = self.keyed_checkout(key="checkout-retry-001")
        self.assertEqual(first.status_code, 201, first.data)
        settled = Order.objects.get(pk=first.data["id"])
        settled.status = "confirmed"
        settled.razorpay_payment_id = "pay_SETTLED"
        settled.save(update_fields=["status", "razorpay_payment_id"])

        replay = self.keyed_checkout(key="checkout-retry-001")

        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], first.data["id"])
        self.assertEqual(Order.objects.count(), 1)

    def test_same_key_for_another_user_is_independent(self):
        first = self.keyed_checkout(key="checkout-retry-001")
        self.assertEqual(first.status_code, 201, first.data)
        self.make_user("other")
        other_client = self.fresh_client()
        self.api_login("other", client=other_client)
        self.seed_session_cart([(self.product, 2)], client=other_client)

        theirs = self.keyed_checkout(key="checkout-retry-001", client=other_client)

        self.assertEqual(theirs.status_code, 201, theirs.data)
        self.assertNotEqual(theirs.data["id"], first.data["id"])
        other_order = Order.objects.get(id=theirs.data["id"])
        self.assertEqual(other_order.user.username, "other")
        self.assertEqual(other_order.idempotency_key, "checkout-retry-001")

        replay = self.keyed_checkout(key="checkout-retry-001", client=other_client)
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], theirs.data["id"])
        self.assertEqual(Order.objects.count(), 2)


@tag("orders")
class IdempotencyDedupCollapseTests(IdempotencyTestBase):
    """A keyed submit that collapses through the SPEC-21-1 keyless guard must
    carry the key onto the collapsed order: the first 2xx for a key owns its
    order across payload drift, so that key can never mint a second one."""

    def test_keyed_collapse_through_keyless_dedup_adopts_the_key(self):
        keyless = self.direct_keyless_checkout()
        self.assertEqual(keyless.status_code, 201, keyless.data)
        self.assertIsNone(Order.objects.get(id=keyless.data["id"]).idempotency_key)

        # the same purchase retried with a key is still the keyless order
        keyed = self.keyed_checkout(key="checkout-retry-001")
        self.assertEqual(keyed.status_code, 200, keyed.data)
        self.assertEqual(keyed.data["id"], keyless.data["id"])

        # the drift defeats the SPEC-21-1 fingerprint; only the key binding
        # can keep the retry on the original order instead of minting another
        drifted = self.keyed_checkout(key="checkout-retry-001", city="Pune")
        self.assertEqual(drifted.status_code, 200, drifted.data)
        self.assertEqual(drifted.data["id"], keyless.data["id"])
        self.assertEqual(drifted.data["order_number"], keyless.data["order_number"])
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(
            Order.objects.get(id=keyless.data["id"]).idempotency_key,
            "checkout-retry-001",
        )

    def test_a_second_key_never_takes_over_the_first_keys_order(self):
        first = self.keyed_checkout(key="checkout-retry-001")
        self.assertEqual(first.status_code, 201, first.data)

        # same payload, different key: a different submission, so it must
        # neither resolve to K1's order nor overwrite K1's binding
        second = self.keyed_checkout(key="checkout-retry-002")
        self.assertEqual(second.status_code, 201, second.data)
        self.assertNotEqual(second.data["id"], first.data["id"])
        self.assertEqual(Order.objects.count(), 2)
        self.assertEqual(
            Order.objects.get(id=first.data["id"]).idempotency_key,
            "checkout-retry-001",
        )
        self.assertEqual(
            Order.objects.get(id=second.data["id"]).idempotency_key,
            "checkout-retry-002",
        )

        # each key keeps resolving to its own order
        replay_first = self.keyed_checkout(key="checkout-retry-001", city="Pune")
        replay_second = self.keyed_checkout(key="checkout-retry-002", city="Pune")
        self.assertEqual(replay_first.status_code, 200, replay_first.data)
        self.assertEqual(replay_first.data["id"], first.data["id"])
        self.assertEqual(replay_second.status_code, 200, replay_second.data)
        self.assertEqual(replay_second.data["id"], second.data["id"])
        self.assertEqual(Order.objects.count(), 2)

    def test_an_existing_key_wins_over_a_matching_keyless_candidate(self):
        """K1 already owns an order. A later K1 submission whose payload
        matches a keyless pending order is still K1's order, not that one:
        the candidate must be left unkeyed for its own caller."""
        first = self.keyed_checkout(key="checkout-retry-001")
        self.assertEqual(first.status_code, 201, first.data)

        keyless = self.direct_keyless_checkout(city="Pune")
        self.assertEqual(keyless.status_code, 201, keyless.data)
        self.assertIsNone(Order.objects.get(id=keyless.data["id"]).idempotency_key)

        replay = self.keyed_checkout(key="checkout-retry-001", city="Pune")

        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], first.data["id"])
        self.assertNotEqual(replay.data["id"], keyless.data["id"])
        self.assertIsNone(Order.objects.get(id=keyless.data["id"]).idempotency_key)
        self.assertEqual(Order.objects.count(), 2)


@tag("orders")
class IdempotencyRaceAuthorityTests(IdempotencyTestBase):
    """The (user, idempotency_key) unique constraint is the concurrency authority; keyless NULL rows can never collide."""

    def test_unique_constraint_rejects_duplicate_key_for_same_user(self):
        self.raw_order(key="checkout-retry-001")

        with self.assertRaises(IntegrityError):
            self.raw_order(key="checkout-retry-001")

    def test_null_keys_stay_distinct(self):
        self.raw_order()
        self.raw_order()

        self.assertEqual(Order.objects.count(), 2)


class GuestIdempotencyTestBase(ApiTestCase):
    def setUp(self):
        self.product = self.make_product(name="Rose Aurum", price="500.00", stock=10)
        self.guest = self.fresh_client()
        self.seed_session_cart([(self.product, 2)], client=self.guest)

    def guest_post(
        self,
        client=None,
        key=None,
        guest_email="guest@example.com",
        **overrides,
    ):
        headers = {}
        if key is not None:
            headers["HTTP_IDEMPOTENCY_KEY"] = key
        return (client or self.guest).post(
            "/api/v1/store/orders/checkout/",
            self.checkout_payload(guest_email=guest_email, **overrides),
            format="json",
            **headers,
        )

    def second_guest_session(self):
        client = self.fresh_client()
        self.seed_session_cart([(self.product, 2)], client=client)
        return client

    def assert_single_order(self):
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(OrderItem.objects.count(), 1)


@tag("orders")
class GuestIdempotencyReplayTests(GuestIdempotencyTestBase):
    def test_keyless_guest_checkout_is_refused_400_and_creates_no_order(self):
        # #122 C3: the refusal is at the HTTP entry, before any order work,
        # so a keyless resubmit can never collapse onto or mint an order.
        first = self.guest_post()

        self.assertEqual(first.status_code, 400, first.data)
        self.assertEqual(first.data["error"], "Idempotency-Key header is required")
        self.assertEqual(Order.objects.count(), 0)

        duplicate = self.guest_post()

        self.assertEqual(duplicate.status_code, 400, duplicate.data)
        self.assertEqual(Order.objects.count(), 0)

    def test_keyed_replay_returns_the_same_order(self):
        first = self.guest_post(key="guest-key-001")
        self.assertEqual(first.status_code, 201, first.data)

        replay = self.guest_post(key="guest-key-001")

        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], first.data["id"])
        self.assert_single_order()

    def test_keyed_replay_with_a_different_address_is_a_409_and_writes_nothing(self):
        first = self.guest_post(key="guest-key-001")
        self.assertEqual(first.status_code, 201, first.data)

        replay = self.guest_post(key="guest-key-001", city="Pune")

        self.assertEqual(replay.status_code, 409, replay.data)
        self.assertIn("idempotency_key_conflict", replay.content.decode())
        self.assertNotIn("guest_token", replay.data)
        self.assert_single_order()
        order = Order.objects.get()
        self.assertEqual(order.city, "Mumbai")
        self.assertEqual(order.idempotency_key, "guest-key-001")

    def test_keyed_replay_with_a_different_cart_is_a_409_and_writes_nothing(self):
        first = self.guest_post(key="guest-key-001")
        self.assertEqual(first.status_code, 201, first.data)
        cart = self.current_cart(self.guest)
        item = cart.items.get()
        item.quantity = 1
        item.save(update_fields=["quantity"])

        replay = self.guest_post(key="guest-key-001")

        self.assertEqual(replay.status_code, 409, replay.data)
        self.assert_single_order()

    def test_keyed_replay_from_another_session_has_no_token(self):
        first = self.guest_post(key="guest-key-001")
        self.assertEqual(first.status_code, 201, first.data)
        self.assertIn("guest_token", first.data)
        token = first.data["guest_token"]

        replay = self.guest_post(
            client=self.second_guest_session(), key="guest-key-001"
        )

        # A different browser session has no proof of the original order:
        # the email + key are not ownership, so the replay is a uniform miss
        # and discloses no order body or token.
        self.assertEqual(replay.status_code, 404, replay.data)
        self.assertNotIn("id", replay.data)
        self.assertNotIn("guest_token", replay.data)
        self.assertNotIn("order_number", replay.content.decode())
        self.assertNotIn(token, replay.content.decode())
        self.assertEqual(replay.data["error"], "Order not found")
        self.assert_single_order()

    def test_keyed_replay_after_settlement_has_no_token(self):
        first = self.guest_post(key="guest-key-001")
        self.assertEqual(first.status_code, 201, first.data)
        self.assertIn("guest_token", first.data)
        token = first.data["guest_token"]
        settled = Order.objects.get(pk=first.data["id"])
        settled.status = "confirmed"
        settled.payment_status = "captured"
        settled.razorpay_payment_id = "pay_SETTLED"
        settled.save(update_fields=["status", "payment_status", "razorpay_payment_id"])

        replay = self.guest_post(key="guest-key-001")

        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], first.data["id"])
        self.assertNotIn("guest_token", replay.data)
        self.assertNotIn(token, replay.content.decode())
        self.assert_single_order()

    def test_keyed_replay_uses_the_canonicalized_guest_email(self):
        first = self.guest_post(key="canonical-key-001", guest_email=" A@B.CO ")
        self.assertEqual(first.status_code, 201, first.data)

        replay = self.guest_post(
            client=self.second_guest_session(),
            key="canonical-key-001",
            guest_email="a@b.co",
        )

        # Canonicalization still selects the same guest row, but a fresh
        # session has no ownership proof, so it cannot read that row.
        self.assertEqual(replay.status_code, 404, replay.data)
        self.assertNotIn("id", replay.data)
        self.assertNotIn("guest_token", replay.data)
        self.assertNotIn("order_number", replay.content.decode())
        self.assertEqual(replay.data["error"], "Order not found")
        self.assert_single_order()


@tag("orders")
class GuestKeyAdoptionTests(GuestIdempotencyTestBase):
    def _seed_keyless_guest_candidate(self):
        """A legacy (pre-#122 C3) keyless pending guest order, seeded directly.

        The HTTP entry now refuses keyless checkouts, so the candidate is
        built as a direct ORM caller would, with the cart linked as proof
        of placement for the adopting replay.
        """
        from products.models import ProductVariant

        candidate = Order.objects.create(
            user=None,
            guest_email="guest@example.com",
            guest_token=f"legacy-keyless-token-{Order.objects.count()}",
            full_name="Buyer Person",
            phone="9876543210",
            address="12 Rose Lane",
            city="Mumbai",
            state="Maharashtra",
            pincode="400001",
            total_amount=Decimal("1000.00"),
        )
        OrderItem.objects.create(
            order=candidate,
            product=self.product,
            product_name=self.product.name,
            variant=ProductVariant.objects.get(product=self.product),
            price=Decimal("500.00"),
            quantity=2,
            subtotal=Decimal("1000.00"),
        )
        cart = self.current_cart(self.guest)
        cart.order = candidate
        cart.save(update_fields=["order"])
        return candidate

    def test_a_keyless_guest_order_adopts_a_key_and_keeps_it(self):
        # task: T-20261120-006
        order = self._seed_keyless_guest_candidate()
        self.assertIsNone(order.idempotency_key)

        # The keyless order is the pending duplicate this key adopts. The guest
        # branch must never take the account's User-row lock.
        adopted = self.guest_post(key="guest-key-001")
        self.assertEqual(adopted.status_code, 200, adopted.data)
        self.assertEqual(adopted.data["id"], order.id)
        self.assertNotIn("guest_token", adopted.data)
        order.refresh_from_db()
        self.assertEqual(order.idempotency_key, "guest-key-001")
        self.assertEqual(Order.objects.count(), 1)

        # A different key is a separate submission: it mints its own order and
        # can never overwrite the first key's binding.
        second = self.guest_post(key="guest-key-002")
        self.assertEqual(second.status_code, 201, second.data)
        self.assertNotEqual(second.data["id"], order.id)
        order.refresh_from_db()
        self.assertEqual(order.idempotency_key, "guest-key-001")
        other = Order.objects.get(id=second.data["id"])
        self.assertEqual(other.idempotency_key, "guest-key-002")
        self.assertEqual(Order.objects.count(), 2)

        # Settle both keyed orders so the dedup window leaves a fresh keyless
        # candidate. Replaying the first key must resolve to its own order,
        # not adopt the candidate (the existing-key probe).
        for settle_me in (order, other):
            settle_me.status = "confirmed"
            settle_me.save(update_fields=["status"])
        candidate_order = self._seed_keyless_guest_candidate()
        self.assertIsNone(candidate_order.idempotency_key)

        # The placing-session proof HTTP minting would have recorded for
        # these orders (the ORM seeds bypass it): ids the guest browser
        # placed, so both the candidate collapse and the K1 replay are
        # disclosed to this session only.
        from orders.checkout.replay import GUEST_ORDER_SESSION_KEY

        placed_session = self.guest.session
        placed_session[GUEST_ORDER_SESSION_KEY] = [
            order.id,
            other.id,
            candidate_order.id,
        ]
        placed_session.save()

        replay = self.guest_post(key="guest-key-001")
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], order.id)
        candidate_order.refresh_from_db()
        self.assertIsNone(candidate_order.idempotency_key)
        self.assertEqual(Order.objects.count(), 3)


@tag("orders")
class AccountGuestEmailIgnoredTests(IdempotencyTestBase):
    def test_account_keyed_replay_ignores_a_body_guest_email(self):
        first = self.keyed_checkout(
            key="account-key-001", guest_email="impostor@example.com"
        )
        self.assertEqual(first.status_code, 201, first.data)
        order = Order.objects.get(id=first.data["id"])
        self.assertEqual(order.user, self.buyer)
        self.assertEqual(order.guest_email, "")
        self.assertIsNone(order.guest_token)

        replay = self.keyed_checkout(
            key="account-key-001", city="Pune", guest_email="other@example.com"
        )

        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data["id"], first.data["id"])
        self.assertNotIn("guest_token", replay.data)
        order.refresh_from_db()
        self.assertEqual(order.guest_email, "")
