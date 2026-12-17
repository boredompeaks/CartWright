"""The order lifecycle hook registry: after-commit observers, no veto.

An agency registers hooks from its own ``AppConfig.ready()`` via
:func:`register_lifecycle_hook`. Hooks run via ``transaction.on_commit``
after the money-moving transaction commits, so a rolled-back transaction
fires nothing and there is no before-commit/veto phase. A raising hook is
logged and swallowed (the ``returns`` after-save rule): it can never roll
back money that already moved. Hooks must be idempotent and outbox-backed
themselves for reliability — a crash between commit and hook loses the
call — and slow hooks add on-commit latency, so heavy work should enqueue
and return.

Payloads are frozen :class:`LifecycleEvent` values carrying pks and scalars
only, never live model instances a hook could mutate or hold past commit.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from django.db import transaction

logger = logging.getLogger("orders.lifecycle")

ORDER_SALE_COMMITTED = "order.sale_committed"
PAYMENT_CAPTURE_HELD = "payment.capture_held"
PAYMENT_CAPTURE_REFUSED = "payment.capture_refused"
PAYMENT_VERIFIED = "payment.verified"
REFUND_SETTLED = "refund.settled"
WEBHOOK_RECORDED = "webhook.recorded"


@dataclass(frozen=True)
class LifecycleEvent:
    """One committed lifecycle fact, handed to hooks. Scalars only."""

    event: str
    order_pk: int | None
    gateway_payment_id: str | None
    amount_minor: int | None
    source: str


LifecycleHook = Callable[[LifecycleEvent], None]

# Event name -> hooks, in registration order.
_HOOKS: dict[str, list[LifecycleHook]] = {}


def register_lifecycle_hook(event: str, hook: LifecycleHook) -> None:
    """Register ``hook`` for ``event``; idempotent per (event, hook)."""
    hooks = _HOOKS.setdefault(event, [])
    if hook not in hooks:
        hooks.append(hook)


def hooks_for(event: str) -> tuple[LifecycleHook, ...]:
    """The hooks registered for ``event``, in registration order."""
    return tuple(_HOOKS.get(event, ()))


def _dispatch(event: str, payload: LifecycleEvent) -> None:
    """Run ``event``'s hooks; a failing one is logged, never raised."""
    for hook in hooks_for(event):
        try:
            hook(payload)
        except Exception:
            logger.exception(
                "Lifecycle hook failed: %s order %s",
                event,
                payload.order_pk,
            )


def emit(event: str, payload: LifecycleEvent) -> None:
    """Dispatch ``payload`` to ``event``'s hooks once the transaction commits.

    No registered hook is a no-op. The callback is discarded when the
    surrounding transaction rolls back.
    """
    transaction.on_commit(lambda: _dispatch(event, payload))
