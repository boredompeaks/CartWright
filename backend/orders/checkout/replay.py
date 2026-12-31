"""Duplicate-window collapse, keyed replay and guest ownership proof."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from cart.services import locked_cart
from common.error_codes import ErrorCode
from common.errors import error_response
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

logger = logging.getLogger("orders.views.checkout")


# Orders this browser placed, so a retry proves ownership without the token.
GUEST_ORDER_SESSION_KEY = "guest_order_ids"


# The email each was placed under: conversion clears the column.
GUEST_ORDER_EMAILS_SESSION_KEY = "guest_order_emails"


GUEST_ORDER_SESSION_LIMIT = 20


def key_conflict():
    return error_response(
        ErrorCode.IDEMPOTENCY_KEY_REUSED,
        "idempotency_key_conflict",
        status.HTTP_409_CONFLICT,
    )


def checkout_response(order, status_code, include_guest_token=False):
    """SC-3.6: the guest token is disclosed only on the minting 201. A lost 201 is
    recovered through the emailed claim code, never by replaying."""
    context = {"include_guest_token": True} if include_guest_token else {}
    return Response(OrderSerializer(order, context=context).data, status=status_code)


def _sole_active_variant_id(product_id, cache):
    if product_id not in cache:
        ids = list(
            ProductVariant.objects.filter(
                product_id=product_id, is_active=True
            ).values_list("id", flat=True)
        )
        cache[product_id] = ids[0] if len(ids) == 1 else None
    return cache[product_id]


def _order_lines(cart_items):
    """Sorted (product, variant, quantity). A legacy line resolves as the snapshot
    does, so a replayed legacy cart still matches its order."""
    cache: dict[int, int | None] = {}
    triples = []
    for item in cart_items:
        variant_id = item.variant_id
        if variant_id is None:
            variant_id = _sole_active_variant_id(item.product_id, cache)
        triples.append((item.product_id, variant_id, item.quantity))
    return sorted(triples, key=lambda triple: (triple[0], triple[1] or 0, triple[2]))


def same_purchase(order, cart_items, coupon, payload):
    """Lines, coupon, shipping payload and delivery option all agree."""
    if _order_lines(order.items.all()) != _order_lines(cart_items):
        return False
    if order.coupon_id != (coupon.pk if coupon else None):
        return False
    return _same_delivery(order, payload)


def _same_delivery(order, payload):
    requested_method, rejection = requested_payment_method(payload)
    if rejection is not None or requested_method != order.payment_method:
        return False
    if not _same_shipping_choice(order, payload):
        return False
    shipping = tuple(payload.get(field) for field in SHIPPING_FIELDS)
    return tuple(getattr(order, field) for field in SHIPPING_FIELDS) == shipping


def _same_shipping_choice(order, payload):
    """A replay naming no option agrees with what the server chose."""
    requested = requested_shipping_code(payload)
    if requested is None:
        return True
    priced_as = order.shipping_method.code if order.shipping_method_id else None
    return priced_as == requested


def _converted_guest_fingerprints(order_ids):
    """``{order_id: keyed guest-email fingerprint}`` from the conversion audit, which
    survives the guest columns being cleared. Keyed and order-scoped, so the log
    alone cannot confirm or link it."""
    events = AuditEvent.objects.filter(
        event_type="order.guest_converted", order_id__in=list(order_ids)
    ).values_list("order_id", "detail")
    return {
        order_id: (detail or {}).get("guest_email_fingerprint")
        for order_id, detail in events
    }


def find_duplicate_pending_order(owner, cart_items, coupon, payload):
    """The owner's recent unpaid order with the same payload. Checkout does not clear
    the cart, so a double-click would otherwise mint a second charge target."""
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
        # Never adopt a converted guest order: its key was cleared, so a fresh account key
        # would bind to the import and every retry would return it.
        converted_ids = _converted_guest_fingerprints(
            [candidate.pk for candidate in candidates]
        )
        candidates = [c for c in candidates if c.pk not in converted_ids]
    for candidate in candidates:
        if same_purchase(candidate, cart_items, coupon, payload):
            return candidate
    return None


def replay_placed_cod(request, user, owner, idempotency_key, cart, body):
    """Keyed retry of a COD placement, which left the cart empty."""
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
        # A guest key names one submission; the lines have left the cart, so only what the
        # body repeats can be compared.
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
                return key_conflict()
        return checkout_response(order, status.HTTP_200_OK)


def remember_guest_order(request, order):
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
    """The email in the body is no credential. Needs the token, the cart binding (orders
    older than the session list) or the session's placed ids."""
    if user is not None:
        return True
    # Direct helper callers only; production always passes the request.
    if request is None:
        return True
    if owns_order(request, order):
        return True
    if cart is not None and cart.order_id == order.id:
        return True
    placed = request.session.get(GUEST_ORDER_SESSION_KEY, [])
    return order.id in placed


def guest_replay_refused(user, request, order, cart):
    """One predicate, so dedup, adoption and keyed replay cannot drift on who sees a
    guest order."""
    return user is None and not _guest_replay_proof(user, request, order, cart)


def replay_stale_cart(
    request, user, owner, idempotency_key, cart, cart_items, coupon, body
):
    """Keyed replay after a capture changed the cart, from the validated snapshot.

    Locks user then cart, and proves a guest against the locked cart, whose order
    binding may postdate preflight. A sign-in merge may have deleted the cart: then
    replay without it, else the ordinary empty-cart 400, never a 500."""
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
    """Conditional UPDATE: binds only while the row has no key."""
    bound = Order.objects.filter(pk=duplicate.pk, idempotency_key__isnull=True).update(
        idempotency_key=idempotency_key
    )
    if bound:
        duplicate.idempotency_key = idempotency_key


def collapse_onto_duplicate(
    duplicate, idempotency_key, user, owner=None, request=None, cart=None
):
    """The 200 collapse and any key adoption, or None to go on to the keyed probe.
    A guest duplicate is shown only to its token holder or placing session."""
    # Direct account-path callers (a log test); production passes the scope.
    if owner is None:
        owner = {"user": user}
    if idempotency_key is None:
        if guest_replay_refused(user, request, duplicate, cart):
            logger.info(
                "Checkout dedup: guest replay of order %s refused (no proof)",
                duplicate.id,
            )
            return order_not_found()

        # INFO: a benign double-submit must not spam WARNING on every re-click.
        logger.info(
            "Checkout dedup: order %s replayed (identical pending submission)",
            duplicate.id,
        )

        return checkout_response(duplicate, status.HTTP_200_OK)

    # [R-9.3.14] Another key's order is a different submission. This must precede the
    # proof check: it is neither disclosed nor adopted, so needs no proof.
    if duplicate.idempotency_key not in (None, idempotency_key):
        return None

    if guest_replay_refused(user, request, duplicate, cart):
        logger.info(
            "Checkout idempotency: guest replay of order %s refused (no proof)",
            duplicate.id,
        )
        return order_not_found()

    if duplicate.idempotency_key is None:
        # Accounts serialize adoption on the user row. A guest has none: its cart row is
        # locked and the (guest_email, key) constraint is the authority.
        lock_user(user)

        duplicate.refresh_from_db(fields=["idempotency_key"])

        # Re-read under the lock: a key that already owns an order is never re-bound.
        if duplicate.idempotency_key is None and not (
            Order.objects.filter(**owner, idempotency_key=idempotency_key).exists()
        ):
            _bind_key_if_keyless(duplicate, idempotency_key)

    return None


def replay_by_key(
    user, owner, idempotency_key, cart_items, coupon, body, request=None, cart=None
):
    """The response when this key already owns an order [R-9.3.14, SPEC-9-01].

    The user row lock serializes same-key submissions, so probe-then-bind is
    race-free; the (user, key) constraint is the last resort. An account replay
    collapses whatever the payload. A guest key names one purchase, so any drift is
    a 409, and email plus key never proves ownership."""
    if idempotency_key is None:
        return None

    lock_user(user)

    replay = (
        Order.objects.filter(**owner, idempotency_key=idempotency_key)
        .prefetch_related("items")
        .first()
    )

    if replay is not None:
        if guest_replay_refused(user, request, replay, cart):
            logger.info(
                "Checkout idempotency: guest replay of order %s refused (no proof)",
                replay.id,
            )
            return order_not_found()

        if user is None and not same_purchase(replay, cart_items, coupon, body):
            return key_conflict()

        logger.info(
            "Checkout idempotency: order %s replayed (Idempotency-Key)",
            replay.id,
        )

        # PR356-r5: no token on a replay, even for a proven guest.
        return checkout_response(replay, status.HTTP_200_OK)

    if user is None:
        # F6b: conversion clears the guest identity and key, so a keyed replay of a
        # converted order would mint a duplicate. Session proof plus a whole-purchase
        # match gets the uniform miss. Sessions older than email recording fall back to
        # the audit fingerprint. No session proof, no match.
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
