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


GUEST_ORDER_SESSION_KEY = "guest_order_ids"


GUEST_ORDER_EMAILS_SESSION_KEY = "guest_order_emails"


GUEST_ORDER_SESSION_LIMIT = 20


def checkout_response(order, status_code, include_guest_token=False):
    """The guest token is disclosed only on the minting 201."""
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
    """Order identity, independent of line order."""
    cache: dict[int, int | None] = {}
    triples = []
    for item in cart_items:
        variant_id = item.variant_id
        if variant_id is None:
            variant_id = _sole_active_variant_id(item.product_id, cache)
        triples.append((item.product_id, variant_id, item.quantity))
    return sorted(triples, key=lambda triple: (triple[0], triple[1] or 0, triple[2]))


def same_purchase(order, cart_items, coupon, payload):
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
    requested = requested_shipping_code(payload)
    if requested is None:
        return True
    priced_as = order.shipping_method.code if order.shipping_method_id else None
    return priced_as == requested


def _converted_guest_fingerprints(order_ids):
    """Guest-email fingerprints of orders since converted to accounts."""
    events = AuditEvent.objects.filter(
        event_type="order.guest_converted", order_id__in=list(order_ids)
    ).values_list("order_id", "detail")
    return {
        order_id: (detail or {}).get("guest_email_fingerprint")
        for order_id, detail in events
    }


def find_duplicate_pending_order(owner, cart_items, coupon, payload):
    """The owner's recent unpaid order with the same payload, if any."""
    cutoff = timezone.now() - timedelta(seconds=settings.CHECKOUT_DEDUP_WINDOW_SECONDS)
    candidates = (
        Order.objects.filter(
            **owner,
            status="pending",
            created_at__gte=cutoff,
        )
        .filter(Q(razorpay_payment_id__isnull=True) | Q(razorpay_payment_id=""))
        .prefetch_related("items")
        .order_by("-created_at")
    )
    candidates = list(candidates)
    if isinstance(owner, dict) and owner.get("user") is not None:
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
        if user is None:
            if cart is None:
                code = body.get("coupon_code")
            else:
                code = checkout_coupon_code(body, cart)
            used = order.coupon.code if order.coupon_id else ""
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
    """An email is no credential: need the token or the placing session."""
    if user is not None:
        return True
    if request is None:
        return True
    if owns_order(request, order):
        return True
    if cart is not None and cart.order_id == order.id:
        return True
    placed = request.session.get(GUEST_ORDER_SESSION_KEY, [])
    return order.id in placed


def guest_replay_refused(user, request, order, cart):
    return user is None and not _guest_replay_proof(user, request, order, cart)


def replay_stale_cart(
    request, user, owner, idempotency_key, cart, cart_items, coupon, body
):
    """Keyed replay after the cart changed. Locks user, then cart."""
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
    bound = Order.objects.filter(pk=duplicate.pk, idempotency_key__isnull=True).update(
        idempotency_key=idempotency_key
    )
    if bound:
        duplicate.idempotency_key = idempotency_key


def collapse_onto_duplicate(
    duplicate, idempotency_key, user, owner=None, request=None, cart=None
):
    """Collapse onto a duplicate, adopting the key if it has none."""
    if owner is None:
        owner = {"user": user}
    if idempotency_key is None:
        if guest_replay_refused(user, request, duplicate, cart):
            logger.info(
                "Checkout dedup: guest replay of order %s refused (no proof)",
                duplicate.id,
            )
            return order_not_found()

        logger.info(
            "Checkout dedup: order %s replayed (identical pending submission)",
            duplicate.id,
        )

        return checkout_response(duplicate, status.HTTP_200_OK)

    if duplicate.idempotency_key not in (None, idempotency_key):
        return None

    if guest_replay_refused(user, request, duplicate, cart):
        logger.info(
            "Checkout idempotency: guest replay of order %s refused (no proof)",
            duplicate.id,
        )
        return order_not_found()

    if duplicate.idempotency_key is None:
        lock_user(user)

        duplicate.refresh_from_db(fields=["idempotency_key"])

        if duplicate.idempotency_key is None and not (
            Order.objects.filter(**owner, idempotency_key=idempotency_key).exists()
        ):
            _bind_key_if_keyless(duplicate, idempotency_key)

    return None


def replay_by_key(
    user, owner, idempotency_key, cart_items, coupon, body, request=None, cart=None
):
    """The response when this key already owns an order. A guest must also match the purchase."""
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
            return Response(
                {"error": "idempotency_key_conflict"},
                status=status.HTTP_409_CONFLICT,
            )

        logger.info(
            "Checkout idempotency: order %s replayed (Idempotency-Key)",
            replay.id,
        )

        return checkout_response(replay, status.HTTP_200_OK)

    if user is None:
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
