"""The one place this store gives money back.

A refund commits in three steps, never one transaction:

1. ``reserve_refund`` locks the order and commits a PENDING row.
2. The gateway call runs outside any transaction and any lock.
3. Settlement is one short atomic block.

Only a refund the gateway reports ``processed`` is booked. One it has not
decided stays PENDING with its gateway id until a webhook or the sweep asks.

A definitive provider refusal or failure leaves a FAILED row. An ambiguous outcome leaves
the row PENDING, because money may have moved; only the sweep or
``reconcile_refund_attempts`` may release it.

Boundaries: the PENDING commit is what makes the promise visible to every other
writer, and the gateway call never holds the order lock. A crashed process
leaves ``gateway_attempted_at`` set, so the sweep records
``reconcile_required``, which refuses new reservations until
``reconcile_refund_attempts`` binds the provider's answer. Amounts use the same
HALF_EVEN rounding as capture.

Layers, lowest first: ``errors``, ``values``, ``amounts``, ``fsm``, ``ledger``,
``gateway``, ``audit``, ``attribution``, ``admission``, ``settlement``,
``outcome``, ``execution``, ``reopen``, ``service``. Each imports only from layers below it;
code outside the package imports from the package itself.
"""

from ..models import REFUND_ALLOWED_TRANSITIONS
from .admission import matching_amount, reserve_refund
from .amounts import parse_amount
from .attribution import (
    EchoNotAdoptable,
    ExpiredRowChanged,
    amount_rules_out,
    echo_candidate,
    record_attempt_note,
    record_is_owned_by,
    record_settles_row,
)
from .errors import (
    RefundGatewayError,
    RefundGatewayFailed,
    RefundGatewayRefused,
    RefundKeyLimit,
    RefundRecoveryPending,
    RefundRefused,
)
from .execution import execute_reservation
from .fsm import transition_refund
from .gateway import gateway_refund_key, refund_payment
from .ledger import (
    apply_refund_to_payment,
    register_refund_booked_hook,
    run_refund_booked_hooks,
    unrepresented_reserved_total,
)
from .outcome import check_gateway_refund, fail_gateway_refund
from .reopen import (
    recover_and_settle,
    settle_echoed_attempt,
    verify_expired_reopen,
)
from .service import execute_reserved_refund, issue_refund
from .settlement import settle_refund
from .values import RESERVATION_TTL, RefundReceipt, Reservation

__all__ = [
    "EchoNotAdoptable",
    "ExpiredRowChanged",
    "REFUND_ALLOWED_TRANSITIONS",
    "RESERVATION_TTL",
    "RefundGatewayError",
    "RefundGatewayFailed",
    "RefundGatewayRefused",
    "RefundReceipt",
    "RefundRecoveryPending",
    "RefundKeyLimit",
    "RefundRefused",
    "Reservation",
    "amount_rules_out",
    "apply_refund_to_payment",
    "check_gateway_refund",
    "echo_candidate",
    "execute_reservation",
    "execute_reserved_refund",
    "fail_gateway_refund",
    "gateway_refund_key",
    "issue_refund",
    "matching_amount",
    "parse_amount",
    "record_attempt_note",
    "record_is_owned_by",
    "record_settles_row",
    "recover_and_settle",
    "refund_payment",
    "register_refund_booked_hook",
    "reserve_refund",
    "run_refund_booked_hooks",
    "settle_echoed_attempt",
    "settle_refund",
    "transition_refund",
    "unrepresented_reserved_total",
    "verify_expired_reopen",
]
