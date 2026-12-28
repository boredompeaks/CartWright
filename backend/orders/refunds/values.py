"""Values passed between the refund modules."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from ..models import Order, Refund

# After this a PENDING row stops reserving money; the sweep marks it FAILED.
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
    claim_token: str | None = None
    issued_at_gateway: bool = False
