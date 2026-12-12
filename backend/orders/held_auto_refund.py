import logging
from types import SimpleNamespace

from django.conf import settings

from .lifecycle import PAYMENT_CAPTURE_HELD, register_lifecycle_hook
from .refunds import RefundGatewayError, RefundRefused, issue_refund

logger = logging.getLogger(__name__)


def auto_refund_held_capture(event):
    if not settings.PAYMENT_HELD_CAPTURE_AUTO_REFUND:
        return
    if event.order_pk is None:
        logger.critical(
            "Held-capture auto-refund: no order pk (payment %s).",
            event.gateway_payment_id,
        )
        return
    # Deterministic key: same order+payment, any replay or restart.
    key = f"held-capture-{event.order_pk}-{event.gateway_payment_id}"
    try:
        # Amount omitted: the seam refunds the remaining balance, which is
        # the held capture less anything already settled. Actor is None:
        # this is a system action, and Refund.actor is nullable.
        issue_refund(
            SimpleNamespace(user=None),
            order_id=event.order_pk,
            reason="Held capture auto-refund",
            idempotency_key=key,
            source="held_capture_auto_refund",
        )
    except RefundRefused as exc:
        logger.critical(
            "Held-capture auto-refund refused for order %s (payment %s): %s [%s]",
            event.order_pk,
            event.gateway_payment_id,
            exc.message,
            exc.code,
        )
    except RefundGatewayError as exc:
        logger.critical(
            "Held-capture auto-refund gateway failure for order %s "
            "(payment %s): %s: %s",
            event.order_pk,
            event.gateway_payment_id,
            type(exc).__name__,
            exc,
        )


def register():
    register_lifecycle_hook(PAYMENT_CAPTURE_HELD, auto_refund_held_capture)
