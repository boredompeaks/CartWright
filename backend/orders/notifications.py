"""Orders-domain notification handlers, registered into the registry.

``guest.claim_code`` carries the one-time recovery code to the order's guest
inbox: the handler re-reads the claim-code row (and its order) at send time,
so the drained mail names the current guest address. The plaintext code
itself must travel in the queued context: ``GuestClaimCode`` stores only its
SHA-256 digest, so the code exists nowhere else to re-read after the
recovery request ends. At a terminal status the intent payload is scrubbed
(PR225-delta1); its ``dedup_key`` still embeds the code, bounded by the
purge sweep deleting terminal intents past the outbox TTL (PR225-delta2).
"""

import logging

from common import notifications
from common.notifications import SendRequest, UnresolvableNotification

from .models import GuestClaimCode

logger = logging.getLogger(__name__)

GUEST_CLAIM_CODE_EVENT = "guest.claim_code"


def _resolve_claim_code(context):
    """The live claim-code row named by the context, or None when unnamed."""
    claim_code = context.get("claim_code")
    if claim_code is None:
        return None
    if isinstance(claim_code, GuestClaimCode):
        return claim_code
    # A stored reference that reached the handler unresolved (direct replay):
    # load the row by its pk, or raise the drain loop's dead-letter signal.
    try:
        return GuestClaimCode.objects.get(pk=claim_code.get("pk"))
    except (AttributeError, GuestClaimCode.DoesNotExist, TypeError, ValueError):
        raise UnresolvableNotification(
            f"guest claim code reference {claim_code!r} is gone"
        ) from None


def _notify_guest_claim_code(context):
    """guest.claim_code -> the claim-code email to the order's guest inbox."""
    claim_code = _resolve_claim_code(context)
    code = context.get("code")
    if claim_code is None or not code:
        # A queued context without the code can never deliver it (only the
        # digest is stored); fail loudly so the row dead-letters, not vanishes.
        raise UnresolvableNotification("guest.claim_code context carries no code")
    order = claim_code.order
    return [
        SendRequest(
            "email",
            order.guest_email,
            "guest_claim_code",
            f"Your Perfume Store order {order.order_number}: claim code",
            {
                "code": code,
                "order_number": order.order_number,
                "expires_minutes": int(GuestClaimCode.TTL.total_seconds() // 60),
            },
            order.pk,
        )
    ]


def register():
    """Register the orders-domain handlers (called from OrdersConfig.ready)."""
    notifications.register_notification_handler(
        GUEST_CLAIM_CODE_EVENT,
        _notify_guest_claim_code,
        channels=("email",),
        category="order",
        terminal_scrub_keys=("code",),
    )
