"""Values passed between the refund modules."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from ..models import Order, Refund

# A reservation lapses after this if the gateway call or the settlement never
# completes: the PENDING row stops reducing the refundable balance and the sweep
# records it as FAILED. It is never silently deleted or left dangling.
RESERVATION_TTL = timedelta(minutes=10)


@dataclass(frozen=True)
class RefundReceipt:
    """What one attempt produced; ``replayed`` means no new gateway call."""

    refund: Refund
    order: Order
    replayed: bool


@dataclass(frozen=True)
class Reservation:
    """The committed reservation a gateway attempt acts on."""

    refund: Refund
    order: Order
    remaining: Decimal
    replayed: bool
    # task: PR193-delta2 -- worker claim token; None on the sync path (ungated).
    claim_token: str | None = None
    # task: PR356-r3 -- the provider already issued this row's money (the
    # settle-timeout marker): a retry only settles it, never resizes or refuses it.
    issued_at_gateway: bool = False
