"""Collapse guards: duplicate window, keyed replay and guest replay proof."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from cart.services import locked_cart
from common.models import AuditEvent
from products.models import ProductVariant

from ..access import guest_email_fingerprint, order_not_found, owns_order
from ..locking import lock_user
from ..models import Order
from ..serializers import OrderSerializer
from ..state import PAYMENT_METHOD_COD
from .coupons import checkout_coupon_code
from .inputs import (
    SHIPPING_FIELDS,
    requested_payment_method,
    requested_shipping_code,
)

# The view's logger name: operators and tests filter on it.
logger = logging.getLogger("orders.views.checkout")


# Guest orders placed by this browser session. Checkout stores the ids beside
# the session cart so a retry from the same browser can prove it placed the
# order without replaying the guest token; a fresh session cannot.
GUEST_ORDER_SESSION_KEY = "guest_order_ids"


# Beside the ids: the canonical guest email each placed order was minted
# under, so a converted order (whose email column is cleared) can still be
# matched to the guest namespace its keyed replay arrives in.
GUEST_ORDER_EMAILS_SESSION_KEY = "guest_order_emails"


GUEST_ORDER_SESSION_LIMIT = 20


def checkout_response(order, status_code, include_guest_token=False):
    """The checkout body. The guest credential is disclosed only when the
    caller opts in, and the only such caller is the minting 201: SC-3.6
    forbids disclosure on a keyed replay, which recovers a lost 201 through
    the emailed claim code instead. Every collapse/replay answer omits it."""
    context = {"include_guest_token": True} if include_guest_token else {}
    return Response(OrderSerializer(order, context=context).data, status=status_code)


def _sole_active_variant_id(product_id, cache):
    """The product's one active variant id, or None; cached per dedup probe."""
    if product_id not in cache:
        ids = list(
            ProductVariant.objects.filter(
                product_id=product_id, is_active=True
            ).values_list("id", flat=True)
        )
        cache[product_id] = ids[0] if len(ids) == 1 else None
    return cache[product_id]


def _order_lines(cart_items):
    """Order identity as sorted (product_id, variant_id, quantity) triples,
    independent of cart iteration order. A legacy (variant-less) line
    resolves to the product's sole active variant — the same resolution
    the snapshot applies — so a replayed legacy cart still matches the
    order it placed."""
    cache: dict[int, int | None] = {}
    triples = []
    for item in cart_items:
        variant_id = item.variant_id
        if variant_id is None:
            variant_id = _sole_active_variant_id(item.product_id, cache)
        triples.append((item.product_id, variant_id, item.quantity))
    return sorted(triples, key=lambda triple: (triple[0], triple[1] or 0, triple[2]))


def same_purchase(order, cart_items, coupon, payload):
    """Does ``order`` describe the purchase this submission is making? Four
    agreements beyond owner identity: cart lines, coupon, full shipping payload
    and delivery option."""
    if _order_lines(order.items.all()) != _order_lines(cart_items):
        return False
    if order.coupon_id != (coupon.pk if coupon else None):
        # a deliberate coupon difference is a new purchase, not a retry
        return False
    return _same_delivery(order, payload)


def _same_delivery(order, payload):
    """Does the payload agree with ``order`` on payment and delivery?"""
    requested_method, rejection = requested_payment_method(payload)
    if rejection is not None or requested_method != order.payment_method:
        # a deliberate payment-method difference is a new purchase too
        return False
    if not _same_shipping_choice(order, payload):
        return False
    shipping = tuple(payload.get(field) for field in SHIPPING_FIELDS)
    return tuple(getattr(order, field) for field in SHIPPING_FIELDS) == shipping


def _same_shipping_choice(order, payload):
    """Does the delivery option this submission names agree with the order's? A
    keyless replay that named no option agrees with whatever the server chose."""
    requested = requested_shipping_code(payload)
    if requested is None:
        return True
    priced_as = order.shipping_method.code if order.shipping_method_id else None
    return priced_as == requested


def _converted_guest_fingerprints(order_ids):
    """``{order_id: keyed guest-email fingerprint}`` for converted orders.

    Conversion (orders.views.guest_claim) is the only writer of the
    ``order.guest_converted`` audit event, and its detail carries the
    fingerprint — provenance that survives the guest columns being cleared.
    The digest is keyed and order-scoped (orders.access), so it is neither
    confirmable nor linkable from the audit log alone.
    """
    events = AuditEvent.objects.filter(
        event_type="order.guest_converted", order_id__in=list(order_ids)
    ).values_list("order_id", "detail")
    return {
        order_id: (detail or {}).get("guest_email_fingerprint")
        for order_id, detail in events
    }


def find_duplicate_pending_order(owner, cart_items, coupon, payload):
    """Return the owner's recent pending order with the identical payload, or
    None to create. Checkout doesn't clear the cart, so a double-click would
    otherwise mint a second payable order (and a second charge target)."""
    cutoff = timezone.now() - timedelta(seconds=settings.CHECKOUT_DEDUP_WINDOW_SECONDS)
    candidates = (
        Order.objects.filter(
            **owner,
            status="pending",
            created_at__gte=cutoff,
        )
        # Payable gate mirrors verify_payment.
        .filter(Q(razorpay_payment_id__isnull=True) | Q(razorpay_payment_id=""))
        .prefetch_related("items")
        .order_by("-created_at")
    )
    candidates = list(candidates)
    if isinstance(owner, dict) and owner.get("user") is not None:
        # An account probe must not adopt a converted guest order: conversion
        # cleared its key, so adoption would bind the fresh account key to
        # the import and every later keyed retry would return it instead of
        # the purchase made under the account. Genuinely keyless account
        # orders (no conversion event) still adopt as before.
        converted_ids = _converted_guest_fingerprints(
            [candidate.pk for candidate in candidates]
        )
        candidates = [c for c in candidates if c.pk not in converted_ids]
    for candidate in candidates:
        if same_purchase(candidate, cart_items, coupon, payload):
            return candidate
    return None


def replay_placed_cod(request, user, owner, idempotency_key, cart, body):
    """The keyed retry of a COD placement, which left the cart empty."""
    if idempotency_key is None:
        return None
    with transaction.atomic():
        lock_user(user)
        order = (
            Order.objects.filter(
                **owner,
                idempotency_key=idempotency_key,
                payment_method=PAYMENT_METHOD_COD,
            )
            .prefetch_related("items")
            .first()
        )
        if order is None or guest_replay_refused(user, request, order, cart):
            return None
        # As in ``replay_by_key``: a guest key names one submission. The lines
        # have left the cart, so only what the body repeats can be compared.
        if user is None:
            if cart is None:
                code = body.get("coupon_code")
            else:
                code = checkout_coupon_code(body, cart)
            used = order.coupon.code if order.coupon_id else ""
            # No coupon named is a change only on the cart that placed the order.
            comparable = code or (cart is not None and cart.order_id == order.pk)
            if not _same_delivery(order, body) or (
                comparable and str(code or "").lower() != used.lower()
            ):
                return Response(
                    {"error": "idempotency_key_conflict"},
                    status=status.HTTP_409_CONFLICT,
                )
        return checkout_response(order, status.HTTP_200_OK)


def remember_guest_order(request, order):
    """Record that this browser session placed ``order``.

    task: T-20261206-002
    The guest token is the portable credential; this session-scoped list is
    the equivalent proof for a same-browser retry that does not re-send it.
    """
    placed = list(request.session.get(GUEST_ORDER_SESSION_KEY, []))
    if order.id not in placed:
        placed.append(order.id)
    emails = dict(request.session.get(GUEST_ORDER_EMAILS_SESSION_KEY, {}))
    emails[str(order.id)] = order.guest_email
    placed = placed[-GUEST_ORDER_SESSION_LIMIT:]
    request.session[GUEST_ORDER_SESSION_KEY] = placed
    request.session[GUEST_ORDER_EMAILS_SESSION_KEY] = {
        str(pk): emails[str(pk)] for pk in placed if str(pk) in emails
    }


def _guest_replay_proof(user, request, order, cart):
    """Whether a guest replay may disclose ``order``.

    task: T-20261206-002
    The email in the body is not a credential: it only selects which guest
    rows are candidates. Disclosure needs the order's token, or proof that
    this browser session placed the order (the ids recorded at checkout, or
    the cart binding for orders placed before the session list existed).
    Account replays are authenticated by the user row.
    """
    if user is not None:
        return True
    if request is None:
        # Compatibility for direct helper callers; production always passes
        # the request whose ownership rule is being enforced.
        return True
    if owns_order(request, order):
        return True
    if cart is not None and cart.order_id == order.id:
        return True
    placed = request.session.get(GUEST_ORDER_SESSION_KEY, [])
    return order.id in placed


def guest_replay_refused(user, request, order, cart):
    """Whether a guest replay must be refused without disclosure.

    task: T-20261206-002
    One predicate so the dedup, adoption and keyed-replay guards cannot drift
    apart on who may see an existing guest order.
    """
    return user is None and not _guest_replay_proof(user, request, order, cart)


def replay_stale_cart(
    request, user, owner, idempotency_key, cart, cart_items, coupon, body
):
    """Answer a keyed replay after a capture changed the cart under us.

    The snapshot passed here is the purchase this submission validated;
    re-reading the cart would lose the comparison that proves the replay is
    that same purchase. The user row is locked first and the cart row second,
    both as the canonical order says, and the LOCKED cart instance (not the
    pre-lock one) is what the guest proof reads - its order binding may have
    been written after preflight. Nothing is disclosed on guest email and key
    alone: ``replay_by_key`` still requires ``_guest_replay_proof`` and the
    whole-purchase match.

    A sign-in merge may delete the session cart between the stale detection
    and this transaction. That is not an error: the replay runs with the cart
    absent (its token/session proofs still apply), and with no replay the
    answer is the ordinary empty-cart refusal, never a 500.
    """
    if idempotency_key is None:
        return None
    with transaction.atomic():
        lock_user(user)
        current = None if cart is None else locked_cart(cart)
        replay = replay_by_key(
            user,
            owner,
            idempotency_key,
            cart_items,
            coupon,
            body,
            request=request,
            cart=current,
        )
        if replay is not None:
            return replay
        if current is None:
            return Response(
                {"error": "Cart is empty"}, status=status.HTTP_400_BAD_REQUEST
            )
        return None


def _bind_key_if_keyless(duplicate, idempotency_key):
    """Conditional UPDATE that binds a key only while the row is keyless.

    task: T-20261206-002
    """
    bound = Order.objects.filter(pk=duplicate.pk, idempotency_key__isnull=True).update(
        idempotency_key=idempotency_key
    )
    if bound:
        duplicate.idempotency_key = idempotency_key


def collapse_onto_duplicate(
    duplicate, idempotency_key, user, owner=None, request=None, cart=None
):
    """The 200 collapse for a duplicate, and the key adoption it may need.

    Returns None when the submission must continue to the keyed probe and
    creation.

    task: T-20261206-002
    A guest duplicate is disclosed only to its token holder or to the session
    that placed it; a cross-session caller with only the email gets the same
    uniform miss as any other non-owner.
    """
    if owner is None:
        # Compatibility for a direct account-path caller (the train-2 log pin
        # drives this helper with the account user); production callers pass
        # the owner scope explicitly.
        owner = {"user": user}
    if idempotency_key is None:
        if guest_replay_refused(user, request, duplicate, cart):
            logger.info(
                "Checkout dedup: guest replay of order %s refused (no proof)",
                duplicate.id,
            )
            return order_not_found()

        # Benign double-submit retry, so INFO: a WARNING here would
        # spam the log on every impatient re-click (same judgement
        # as verify_payment's already-processed skip).
        logger.info(
            "Checkout dedup: order %s replayed (identical pending submission)",
            duplicate.id,  # task: T-20261118-009: order pk, not customer name
        )

        # Scoped by `owner` above AND by `same_purchase`, so this
        # can only ever hand back a submission that agrees with the
        # caller's own identity, on the complete shipping payload,
        # on the delivery option, on the cart contents and on the
        # coupon, inside the dedup window -- five independent
        # agreements, which is what "the same purchase attempt"
        # means for a double-click or a client retry.
        return checkout_response(duplicate, status.HTTP_200_OK)

    # [R-9.3.14] A keyed retry may adopt only a still-keyless
    # candidate. A candidate another key already owns is a
    # different submission, so it falls through to the keyed probe
    # (and creation) instead of resolving this key to that order.
    #
    # task: T-20261210-006
    # That fall-through must happen before the ownership check: a
    # candidate bound to a different key is never disclosed or adopted
    # here, so a cross-session caller naming its own key needs no proof
    # against it. The proof guard below still covers the keyless
    # adoption and same-key replay cases, and replay_by_key re-checks
    # proof when the submitted key itself matches.
    if duplicate.idempotency_key not in (None, idempotency_key):
        return None

    if guest_replay_refused(user, request, duplicate, cart):
        logger.info(
            "Checkout idempotency: guest replay of order %s refused (no proof)",
            duplicate.id,
        )
        return order_not_found()

    if duplicate.idempotency_key is None:
        # task: T-20261120-006
        # An account serializes key adoption on its user row. A guest has no
        # user row to lock (and must never lock one anonymously); its cart row
        # is already locked, while the (guest_email, key) unique constraint is
        # the cross-session authority.
        lock_user(user)

        duplicate.refresh_from_db(fields=["idempotency_key"])

        # task: IDEM-20261117-local-001
        # The user-row lock excludes every other keyed writer, so a key that
        # already owns an order is read here, never re-bound: the keyed probe
        # that follows answers with that order.
        if duplicate.idempotency_key is None and not (
            Order.objects.filter(**owner, idempotency_key=idempotency_key).exists()
        ):
            _bind_key_if_keyless(duplicate, idempotency_key)

    return None


def replay_by_key(
    user, owner, idempotency_key, cart_items, coupon, body, request=None, cart=None
):
    """The keyed-replay collapse: the 200 when this key already owns an order.

    [R-9.3.14]/[R-9.3.19] SPEC-9-01: key-based replay collapse. An authenticated
    caller's user row is locked first so two cross-session submissions carrying
    the same key serialize here -- the loser's probe runs only after the winner
    committed, which makes the probe-then-bind race-free (the
    (user, idempotency_key) unique constraint stays the last-resort authority).
    This composes behind the SPEC-21-1 guard that runs before it, which stays
    the first line of defence for keyless same-session double-clicks: an account
    keyed replay collapses onto the original order regardless of payload drift,
    the dedup window, or a settled first attempt, and never mints a second
    order_number.

    A guest key still names one purchase attempt, so a replay whose cart,
    coupon, shipping payload or delivery option differs is a 409 conflict
    instead of collapsing onto the original order. The caller already holds the
    guest's cart-row lock, and there is no anonymous user row to lock.

    task: T-20261206-002
    For a guest, the key and email are not proof of ownership: disclosure
    requires the token or the session whose cart was bound to the replay.
    """
    if idempotency_key is None:
        return None

    lock_user(user)

    replay = (
        Order.objects.filter(**owner, idempotency_key=idempotency_key)
        .prefetch_related("items")
        .first()
    )

    if replay is not None:
        # task: T-20261206-002
        if guest_replay_refused(user, request, replay, cart):
            logger.info(
                "Checkout idempotency: guest replay of order %s refused (no proof)",
                replay.id,
            )
            return order_not_found()

        # task: T-20261120-006
        if user is None and not same_purchase(replay, cart_items, coupon, body):
            return Response(
                {"error": "idempotency_key_conflict"},
                status=status.HTTP_409_CONFLICT,
            )

        # A guest's (email, key) pair proves no account identity, so only a
        # whole-purchase match above makes this the same submission.
        #
        # Benign keyed retry, so INFO: same judgement as the dedup
        # guard's collapse log above.
        logger.info(
            "Checkout idempotency: order %s replayed (Idempotency-Key)",
            replay.id,  # task: T-20261118-009: order pk, not customer name
        )

        # task: PR356-r5 -- SC-3.6: the raw guest token is disclosed only in
        # the original 201 response, never on a keyed replay -- even to the
        # proven guest above. That proof decides whether the order identity is
        # disclosed at all; a client whose 201 was lost recovers the
        # credential through the single-use claim code mailed to the order's
        # inbox (guest/recovery -> guest/claim), not by replaying the key.
        return checkout_response(replay, status.HTTP_200_OK)

    if user is None:
        # F6b: conversion clears the guest identity (guest_email/guest_token)
        # and the checkout key the probes above key on, so an identical keyed
        # replay of a converted order would otherwise mint a duplicate. The
        # placing session's proof (ids + the guest email each was minted
        # under) plus a whole-purchase match names that converted submission
        # in this guest namespace; answer the uniform miss and disclose
        # nothing. Another guest namespace, or an account order merely
        # sharing the key, is an independent submission and never matches.
        placed_ids = (
            request.session.get(GUEST_ORDER_SESSION_KEY, [])
            if request is not None
            else []
        )
        recorded_emails = (
            request.session.get(GUEST_ORDER_EMAILS_SESSION_KEY, {})
            if request is not None
            else {}
        )
        submitted_email = owner.get("guest_email") if isinstance(owner, dict) else None
        converted_candidates = list(
            Order.objects.filter(
                pk__in=placed_ids,
                user__isnull=False,
            ).prefetch_related("items")
        )
        # A placing session from before email recording has the id but no
        # email entry; the conversion audit fingerprint matches the submitted
        # namespace instead. No session proof, no match either way.
        fingerprints = _converted_guest_fingerprints(
            [candidate.pk for candidate in converted_candidates]
        )
        if any(
            (
                (
                    submitted_email
                    and recorded_emails.get(str(candidate.pk)) == submitted_email
                )
                or (
                    submitted_email
                    and fingerprints.get(candidate.pk)
                    == guest_email_fingerprint(candidate.pk, submitted_email)
                )
            )
            and same_purchase(candidate, cart_items, coupon, body)
            for candidate in converted_candidates
        ):
            return order_not_found()

    return None
