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
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
    throttle_scope,
)
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle

from common import notifications
from common.models import AuditEvent
from config.openapi import ERROR_ENVELOPE_REF

from ..access import (
    GUEST_TOKEN_HEADER,
    guest_email_fingerprint,
    guest_token,
    is_lookup_safe,
)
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


def _order_number(body):
    """The submitted order number when it can be a stored one, else ``""``.

    PostgreSQL refuses NUL in text and a control byte can never match a
    stored order number, so an unsafe value is treated as absent: recovery
    keeps its uniform 200 and claim its uniform 400 instead of a DataError
    500 that would tell the two apart. (task: #82)
    """
    order_number = _text(body, "order_number")
    return order_number if is_lookup_safe(order_number) else ""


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


_RECOVERY_REQUEST = inline_serializer(
    name="GuestClaimRecoveryRequest",
    fields={
        "email": serializers.EmailField(),
        "order_number": serializers.CharField(),
    },
)
_RECOVERY_RESPONSE = inline_serializer(
    name="GuestClaimRecoveryResponse",
    fields={
        "message": serializers.CharField(),
    },
)
_CLAIM_REQUEST = inline_serializer(
    name="GuestClaimRequest",
    fields={
        "order_number": serializers.CharField(),
        "code": serializers.CharField(),
    },
)


@extend_schema(
    request=_RECOVERY_REQUEST,
    auth=[],
    responses={200: _RECOVERY_RESPONSE},
)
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
    order_number = _order_number(body)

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
        claim_code_row = None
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
            claim_code_row = GuestClaimCode.objects.create(
                order=order,
                code_hash=GuestClaimCode.hash_code(code),
                expires_at=GuestClaimCode.expiry_from_now(now),
            )
        # Durable intent (F0): the mail is queued per claim-code pk, so a
        # superseded code's mail never collapses with its replacement's and a
        # failed enqueue replays instead of vanishing. The handler re-reads
        # the guest inbox at send time; the plaintext code rides the queued
        # context because only its digest is stored. enqueue_durable never
        # raises, so None is the only failure signal.
        intent = notifications.enqueue_durable(
            "guest.claim_code",
            {"claim_code": claim_code_row, "code": code},
            occurrence=str(claim_code_row.pk),
        )
        if intent is None:
            # The uniform 200 stands: a mail outage must not turn recovery
            # into an existence oracle. The code itself is never logged;
            # the owner simply requests a fresh one.
            logger.error("guest claim email could not be queued for order %s", order.pk)

    return _uniform_recovery()


@extend_schema(
    request=_CLAIM_REQUEST,
    auth=[],
    responses={200: OrderSerializer, 400: ERROR_ENVELOPE_REF},
)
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
    order_number = _order_number(body)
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
        # Conditional on still-guest: a conversion committed after the read
        # above cleared the token, and rotating it back would violate the XOR
        # constraint (a 500 oracle). Zero rows rolls the code spend back too.
        rotated = Order.objects.filter(pk=order.pk, user__isnull=True).update(
            guest_token=new_token
        )
        if not rotated:
            transaction.set_rollback(True)
            return _invalid_claim()
        order.guest_token = new_token

    logger.info("guest order %s token rotated via claim code", order.pk)
    return Response(OrderSerializer(order, context={"include_guest_token": True}).data)


@extend_schema(
    request=None,
    parameters=[
        OpenApiParameter(
            name=GUEST_TOKEN_HEADER,
            type=str,
            location=OpenApiParameter.HEADER,
            required=True,
            description="The guest token being spent to claim the order into "
            "the caller's account.",
        )
    ],
    responses={
        200: OrderSerializer,
        401: ERROR_ENVELOPE_REF,
        404: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
# Authenticated: the account session is the credential after conversion, and
# the presented guest token is spent proving ownership of this one order.
@permission_classes([IsAuthenticated])
def guest_claim_account(request):
    """POST guest/claim-account/ with X-Guest-Order-Token: convert the guest
    order the token names into an order of the caller's account.

    Lookup is by token alone (never by id+user), so every miss - absent or
    wrong token, already-converted order, another account's order - is the
    one uniform 404 the guest read answers. Conversion locks only the order
    row, so no code->order lock inversion against claim/recovery is possible.
    """
    token = guest_token(request)
    if not token:
        raise NotFound("Order not found")
    with transaction.atomic():
        order = (
            Order.objects.select_for_update()
            .filter(guest_token=token, user__isnull=True)
            .exclude(guest_email="")
            .first()
        )
        if order is None:
            raise NotFound("Order not found")
        # The rowcount gate is the race authority: exactly one concurrent
        # conversion's conditional UPDATE matches (guest_token still presented,
        # still user-less); the loser updates nothing and answers 404.
        # The guest checkout key is cleared too: carried into the account
        # namespace it could collide with the account's own keyed order (500
        # on every retry) or hijack its replay lookup. The converted-order
        # replay guard matches on session proof + email instead.
        updated = Order.objects.filter(
            pk=order.pk,
            guest_token=token,
            user__isnull=True,
            guest_email__gt="",
        ).update(
            user=request.user,
            guest_email="",
            guest_token=None,
            idempotency_key=None,
        )
        if not updated:
            raise NotFound("Order not found")
        # Provenance survives conversion in the audit trail: a keyed,
        # order-scoped fingerprint of the original guest email (never the
        # address itself), so checkout can tell a converted order from a
        # native account order and match a legacy placing session that
        # recorded no email metadata. Keyed and scoped so a log reader can
        # neither confirm an address nor link orders that share one.
        AuditEvent.record(
            "order.guest_converted",
            actor=request.user,
            order=order,
            detail={
                "order_id": order.pk,
                "guest_email_fingerprint": guest_email_fingerprint(
                    order.pk, order.guest_email
                ),
            },
            source=AuditEvent.Source.API,
        )
        order.user = request.user
        order.guest_email = ""
        order.guest_token = None
        order.idempotency_key = None
    return Response(OrderSerializer(order).data)
