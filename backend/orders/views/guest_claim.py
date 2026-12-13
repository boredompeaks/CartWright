"""Guest order recovery and claim (#82): a lost guest token is recoverable
from the order's inbox, exactly once per code.

``POST guest/recovery/`` always answers the same 200, whether or not the
(email, order_number) pair matches a guest order, so it is not an existence
oracle; a fresh one-time code is mailed ONLY to the order's ``guest_email``
when the pair matches, and the code is disclosed nowhere else (stored only
as its SHA-256 digest, on ``GuestClaimCode``). ``POST guest/claim/`` spends
that code through one conditional UPDATE and rotates ``order.guest_token``;
the new token is disclosed once, in the claim response, and the old token
dies with the same commit. Every claim failure - unknown order, account
order, wrong code, expired code, consumed code, locked-out code - answers
the one uniform invalid body.
"""

import hashlib
import logging
import secrets
import unicodedata

from django.db import connection, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
    throttle_scope,
)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle

from common import notifications

from ..models import GuestClaimCode, Order
from ..serializers import OrderSerializer

logger = logging.getLogger(__name__)

_RECOVERY_MESSAGE = "If that order exists for this email, a claim code has been sent."
_INVALID_CLAIM = {"error": "Invalid or expired claim code"}


def _object_body(data):
    """The write body as a dict, or ``{}`` when it is not a JSON object; a
    non-object body must degrade to the uniform answers below, never a 500."""
    return data if isinstance(data, dict) else {}


def _text(body, field):
    """The field as stripped text, or ``""`` when absent or not a string."""
    value = body.get(field)
    return value.strip() if isinstance(value, str) else ""


def _fold_email(value):
    """One equivalence folding for throttle keys and the recovery match:
    NFKC + casefold, so spellings the match accepts (fullwidth, Kelvin
    sign, sharp-s) share one throttle budget instead of splitting it."""
    return unicodedata.normalize("NFKC", value).casefold()


def _canonical_email(body):
    """The submitted email folded by :func:`_fold_email`, or ``""``."""
    return _fold_email(_text(body, "email"))


class _GuestRecoveryThrottle(SimpleRateThrottle):
    """Recovery budget keyed by client IP plus the submitted email.

    This class keeps one mailbox from being mail-bombed through rotating
    client addresses, and hashing the email keeps it out of cache keys (the
    guest-payment throttle's idiom)."""

    scope = "guest_recovery"

    def get_cache_key(self, request, view):
        body = _object_body(request.data)
        digest = hashlib.sha256(_canonical_email(body).encode("utf-8")).hexdigest()
        return self.cache_format % {
            "scope": self.scope,
            "ident": f"{self.get_ident(request)}:{digest}",
        }


class _GuestClaimThrottle(SimpleRateThrottle):
    """Claim budget keyed by client IP plus the named order number.

    The per-order lockout counter on the code row is the authority; this
    bounds claim traffic per (IP, order) before any row is touched. The
    code itself never enters a cache key."""

    scope = "guest_claim"

    def get_cache_key(self, request, view):
        body = _object_body(request.data)
        return self.cache_format % {
            "scope": self.scope,
            "ident": f"{self.get_ident(request)}:{_text(body, 'order_number')}",
        }


def _uniform_recovery():
    """The one recovery answer, for a hit, a miss and a malformed body."""
    return Response({"message": _RECOVERY_MESSAGE})


def _invalid_claim():
    """The one claim-failure answer, for every failure shape alike."""
    return Response(dict(_INVALID_CLAIM), status=status.HTTP_400_BAD_REQUEST)


@api_view(["POST"])
# Public: the caller has lost the token, so the inbox is the only credential
# being proven - and only the order's own guest_email ever receives a code.
@permission_classes([AllowAny])
@throttle_classes([_GuestRecoveryThrottle])
@throttle_scope("guest_recovery")
def guest_claim_recovery(request):
    """POST {email, order_number}: mail a fresh claim code to the order's
    guest inbox when the pair matches a guest order; answer 200 either way."""
    body = _object_body(request.data)
    email = _canonical_email(body)
    order_number = _text(body, "order_number")

    order = None
    if email and order_number:
        # Checkout stores the canonical lowercase form, but a staff-edited
        # guest_email may carry mixed case; fold the stored spelling with
        # the same folding the throttle uses, so the match and the budget
        # share one equivalence class.
        candidate = Order.objects.filter(
            order_number=order_number,
            user__isnull=True,
        ).first()
        if candidate is not None and _fold_email(candidate.guest_email) == email:
            order = candidate

    if order is not None:
        code = secrets.token_urlsafe(32)
        now = timezone.now()
        with transaction.atomic():
            if connection.vendor == "postgresql":
                # Concurrent recoveries (#82 F6a): under READ COMMITTED each
                # supersede UPDATE sees only codes committed before its
                # statement started, so two racing recoveries can both
                # insert and leave two live codes. Serialize per order on
                # an advisory lock; the loser supersedes the winner's
                # fresh code, leaving exactly one live code.
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                        [f"guest-claim-recovery:{order.pk}"],
                    )
            # Recovery supersedes every live code for the order, so at most
            # one code is claimable at a time and the attempt counter counts
            # failed claims against the order's live code.
            GuestClaimCode.objects.filter(order=order, consumed_at__isnull=True).update(
                consumed_at=now
            )
            GuestClaimCode.objects.create(
                order=order,
                code_hash=GuestClaimCode.hash_code(code),
                expires_at=GuestClaimCode.expiry_from_now(now),
            )
        try:
            notifications.send_email(
                "guest_claim_code",
                {
                    "code": code,
                    "order_number": order.order_number,
                    "expires_minutes": int(GuestClaimCode.TTL.total_seconds() // 60),
                },
                f"Your Perfume Store order {order.order_number}: claim code",
                order.guest_email,
                reference=order.pk,
            )
        except Exception:
            # The uniform 200 stands either way: a mail outage must not turn
            # recovery into an existence oracle. The code itself is never
            # logged; the owner simply requests a fresh one.
            logger.warning("guest claim email could not be sent for order %s", order.pk)

    return _uniform_recovery()


@api_view(["POST"])
# Public: the emailed one-time code is the credential this endpoint presents.
@permission_classes([AllowAny])
@throttle_classes([_GuestClaimThrottle])
@throttle_scope("guest_claim")
def guest_claim(request):
    """POST {order_number, code}: spend the code and rotate the guest token.

    The new token appears in this response only (the second and last
    disclosure site beside the minting checkout 201); a replay of the spent
    code fails without disclosing or rotating anything."""
    body = _object_body(request.data)
    order_number = _text(body, "order_number")
    code = _text(body, "code")

    if not order_number or not code:
        return _invalid_claim()

    order = Order.objects.filter(order_number=order_number, user__isnull=True).first()
    if order is None:
        return _invalid_claim()

    now = timezone.now()
    candidate = (
        GuestClaimCode.objects.filter(
            order=order, consumed_at__isnull=True, expires_at__gt=now
        )
        .order_by("-created_at", "-id")
        .first()
    )
    if candidate is None:
        return _invalid_claim()

    digest = GuestClaimCode.hash_code(code)
    if not secrets.compare_digest(candidate.code_hash, digest):
        candidate.record_failed_attempt()
        return _invalid_claim()

    with transaction.atomic():
        if not candidate.consume(digest, now):
            return _invalid_claim()
        new_token = secrets.token_urlsafe(32)
        Order.objects.filter(pk=order.pk).update(guest_token=new_token)
        order.guest_token = new_token

    logger.info("guest order %s token rotated via claim code", order.pk)
    return Response(OrderSerializer(order, context={"include_guest_token": True}).data)
