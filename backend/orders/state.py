"""Order lifecycle state machine - the single source of truth.

Holds the status choices, transition tables and helpers for both the legacy
single status and the explicit payment/fulfilment dimensions, plus the
audit-trigger and webhook-event vocabularies. It must stay
dependency-free (no Django or model imports): the 0012 data migration imports
the legacy->dimensions mapping, and this module is imported by models, admin
and views alike."""

# ``Callable`` is a runtime import, not typing-only: it appears in the
# module-level annotation below, evaluated at import. ``TYPE_CHECKING`` gates
# the model reference so this module stays dependency-free.
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from orders.models import Order

STATUS_CHOICES = [
    ("pending", "Pending"),
    ("confirmed", "Confirmed"),
    ("shipped", "Shipped"),
    ("delivered", "Delivered"),
    ("cancelled", "Cancelled"),
]

# Cancelling a *paid* order is deliberately impossible: the machine declares no
# edge into "cancelled" from confirmed/shipped/delivered. Its money comes back
# through the refund seam, which moves the payment dimension, not the status.
ALLOWED_TRANSITIONS = {
    "pending": {"confirmed", "cancelled"},
    "confirmed": {"shipped"},
    "shipped": {"delivered"},
    "delivered": set(),
    "cancelled": set(),
}


def transition_allowed(old_status: str, new_status: str) -> bool:
    return new_status == old_status or new_status in ALLOWED_TRANSITIONS.get(
        old_status, set()
    )


# Only NAMES the candidate edge; transition_allowed is still the single gate, so
# a revoked machine edge 409s instead of silently widening the machine.
ADMIN_FULFILMENT_NEXT = {
    "pending": "confirmed",
    "confirmed": "shipped",
    "shipped": "delivered",
}

# The statuses a packing/shipping step can still be taken FROM. Derived from
# ADMIN_FULFILMENT_NEXT so the queue can never list a status the machine will
# not advance.
FULFILMENT_QUEUE_STATUSES = tuple(ADMIN_FULFILMENT_NEXT)

# Transition preconditions: what must be TRUE about the row before a legal
# move. Each entry is a callable receiving the Order and returning failure
# reasons (empty = met); the ORM-backed checks live in orders.models and
# register at import. Annotated because an empty {} gives mypy nothing to infer.
TRANSITION_PRECONDITIONS: dict[str, list[Callable[["Order"], list[str]]]] = {}


def register_transition_preconditions(
    status: str, *checks: Callable[["Order"], list[str]]
) -> None:
    """Attach precondition callables to a status.

    Appending, not replacing, is deliberate: the built-ins and the shipment
    checks compose."""
    TRANSITION_PRECONDITIONS.setdefault(status, []).extend(checks)


def precondition_failures(order: "Order", new_status: str) -> list[str]:
    """Every unmet-precondition reason for moving ``order`` to ``new_status``.

    Writers call this beside transition_allowed: the machine gate says the edge
    exists, this says the row qualifies. Empty list = clear to proceed."""
    failures: list[str] = []
    for check in TRANSITION_PRECONDITIONS.get(new_status, ()):
        failures.extend(check(order) or [])
    return failures


# The legacy single status conflates "did they pay" with "did we ship"; these
# dimensions separate the questions. Ambiguous values like "success" are
# deliberately absent.
PAYMENT_STATUS_CHOICES = [
    ("pending", "Pending"),
    ("captured", "Captured"),
    ("failed", "Failed"),
    ("partially_refunded", "Partially refunded"),
    ("refunded", "Refunded"),
    # F3 COD money states: the cash is promised at checkout, collected only
    # at the door, and refused when the parcel comes back undelivered.
    ("cod_pending", "Cash on delivery pending"),
    ("cod_collected", "Cash on delivery collected"),
    ("cod_refused", "Cash on delivery refused"),
]

FULFILMENT_STATUS_CHOICES = [
    ("unfulfilled", "Unfulfilled"),
    ("partially_fulfilled", "Partially fulfilled"),
    ("fulfilled", "Fulfilled"),
]

# The fulfilment dimension moves only along a declared edge, mirroring
# transition_allowed/payment_transition_allowed (self-transitions stay legal
# for idempotent replays). unfulfilled -> fulfilled is a declared one-step
# jump, not two steps: every current writer (bulk/manual fulfil, shipment
# sync, webhook capture) makes it in one save, and partially_fulfilled is
# the landing value parcel aggregates will use later (#66 slice 2).
FULFILMENT_ALLOWED_TRANSITIONS = {
    "unfulfilled": {"partially_fulfilled", "fulfilled"},
    "partially_fulfilled": {"fulfilled"},
    "fulfilled": set(),
}


def fulfilment_transition_allowed(old_fulfilment: str, new_fulfilment: str) -> bool:
    return new_fulfilment == old_fulfilment or new_fulfilment in (
        FULFILMENT_ALLOWED_TRANSITIONS.get(old_fulfilment, set())
    )


# The parcel states that mean a parcel has left the store, as the fulfilment
# aggregate reads them. The shipment vocabulary itself is owned by
# shipping.models; this is the fulfilment READING of it, and a shipping test
# pins the two together so a new parcel state cannot silently drop out.
# ``exception`` is deliberately absent: it can precede dispatch (a label that
# never left) and is not proof the parcel shipped, so it never counts toward
# fulfilled on its own.
PARCEL_DISPATCHED_OR_BEYOND = frozenset({"dispatched", "in_transit", "delivered"})


def fulfilment_for_parcels(statuses: Iterable[str]) -> str:
    """The fulfilment dimension an order's parcels imply, by dispatch count.

    No parcel dispatched-or-beyond -> ``unfulfilled``; some but not all ->
    ``partially_fulfilled``; every parcel -> ``fulfilled``. A split order is
    therefore never reported fulfilled on its first dispatched parcel. Pure
    over the given statuses: callers own the read, this owns the aggregate.
    """
    statuses = list(statuses)
    dispatched = sum(1 for status in statuses if status in PARCEL_DISPATCHED_OR_BEYOND)
    if not dispatched:
        return "unfulfilled"
    if dispatched == len(statuses):
        return "fulfilled"
    return "partially_fulfilled"


# Rank of the fulfilment dimension, derived from the declared choices so the
# never-regress merge and the edge table cannot disagree about the order.
FULFILMENT_RANK = {
    value: rank for rank, (value, _label) in enumerate(FULFILMENT_STATUS_CHOICES)
}


def max_fulfilment(current: str, proposed: str) -> str:
    """The further-along of two fulfilment values: the dimension never regresses.

    Parcel events arrive out of order (a returned parcel after a dispatched
    sibling, a replay, a late label), and the save() edge guard refuses a
    backwards move, so the aggregate is merged with the stored value by rank
    rather than written raw.
    """
    return max((current, proposed), key=lambda value: FULFILMENT_RANK.get(value, -1))


# COD needs a marker on the order so the machine can branch its preconditions;
# prepaid is the store's default behavior.
PAYMENT_METHOD_PREPAID = "prepaid"
PAYMENT_METHOD_COD = "cod"

PAYMENT_METHOD_CHOICES = [
    (PAYMENT_METHOD_PREPAID, "Prepaid"),
    (PAYMENT_METHOD_COD, "Cash on delivery"),
]

# The payment dimension moves only along a declared edge, mirroring
# transition_allowed (self-transitions stay legal for idempotent replays).
# failed -> captured is the RETRY edge: a failed verification leaves the order
# status untouched, so the next successful verify captures normally.
# COD enters at creation as cod_pending (initial value, not an edge) and
# moves only on carrier outcomes: collected at delivered, refused at RTO.
# Exception moves no money (QC flag only - F1 ranks it recoverable, so a
# redelivery can still collect). A pre-dispatch cancel writes NO payment
# edge: cancelled +
# cod_pending is terminal via the status machine and honestly says the cash
# was never collected and never will be (the gateway's "pending" would lie
# about a channel this order never had).
PAYMENT_ALLOWED_TRANSITIONS = {
    "pending": {"captured", "failed"},
    "captured": {"partially_refunded", "refunded"},
    "partially_refunded": {"refunded"},
    "failed": {"captured"},
    "refunded": set(),
    "cod_pending": {"cod_collected", "cod_refused"},
    "cod_collected": set(),
    "cod_refused": set(),
}


def payment_transition_allowed(old_payment: str, new_payment: str) -> bool:
    return new_payment == old_payment or new_payment in PAYMENT_ALLOWED_TRANSITIONS.get(
        old_payment, set()
    )


# Every legacy status maps to BOTH dimensions; the 0012 data migration
# backfills from this, so a missing key would leave live rows un-backfilled.
LEGACY_STATUS_DIMENSIONS = {
    "pending": ("pending", "unfulfilled"),
    "confirmed": ("captured", "unfulfilled"),
    "shipped": ("captured", "fulfilled"),
    "delivered": ("captured", "fulfilled"),
    "cancelled": ("pending", "unfulfilled"),
}


# The COD payment dimension beside each legacy status: LEGACY above stays
# the prepaid reading (the returns derivation reads it), so a COD order's
# shipped/delivered rows never derive as captured.
COD_STATUS_DIMENSIONS = {
    "pending": "cod_pending",
    "confirmed": "cod_pending",
    "shipped": "cod_pending",
    "delivered": "cod_collected",
    "cancelled": "cod_pending",
}

# Said by every door that refuses to cancel an order whose cash is recorded.
COD_COLLECTED_ADVICE = (
    "Pay the customer back directly. A customer with an account can also ask for "
    "a return within your return window: approve it and mark it received. When "
    "the goods are back, add them to stock under Products > Adjust stock (use the "
    "stock API for a product with several variants)."
)

# Every COD money value, for guards that must refuse the gateway seams.
COD_PAYMENT_STATUSES = frozenset({"cod_pending", "cod_collected", "cod_refused"})


def payment_for_status(status: str, payment_method: str | None = None) -> str:
    """The payment-dimension value implied by a legacy single status."""
    if payment_method == PAYMENT_METHOD_COD:
        return COD_STATUS_DIMENSIONS[status]
    return LEGACY_STATUS_DIMENSIONS[status][0]


def fulfilment_for_status(status: str) -> str:
    """The fulfilment-dimension value implied by a legacy single status."""
    return LEGACY_STATUS_DIMENSIONS[status][1]


# The payment value a capture writes, named here so both capture writers ask
# the machine rather than restating it.
PAYMENT_CAPTURED = "captured"


def _reachable_payment_values(root: str) -> set[str]:
    """Every payment value reachable from ``root`` along declared edges.

    Breadth-first over ``PAYMENT_ALLOWED_TRANSITIONS``, so the answer is
    whatever the machine says rather than whatever a caller listed.
    """
    seen, frontier = {root}, [root]
    while frontier:
        for target in PAYMENT_ALLOWED_TRANSITIONS.get(frontier.pop(), set()):
            if target not in seen:
                seen.add(target)
                frontier.append(target)
    return seen


# Payment values meaning the customer has paid and the store still holds some
# money: the closure of PAYMENT_ALLOWED_TRANSITIONS from captured, less the
# values with no outgoing edge (which excludes "refunded"). DERIVED, NEVER
# LISTED - a literal here is what once let the returns gate fall behind the
# machine.
CAPTURED_MONEY_PAYMENT_STATUSES = frozenset(
    value
    for value in _reachable_payment_values(PAYMENT_CAPTURED)
    if PAYMENT_ALLOWED_TRANSITIONS.get(value)
)

# The values that prove a CAPTURE already happened: the same closure WITHOUT
# the sink filter, so "refunded" counts - the sale was committed and then
# unwound. Dropping it would let the inventory guard treat a refunded order as
# never sold and decrement its stock a second time.
CAPTURED_SALE_PAYMENT_STATUSES = frozenset(_reachable_payment_values(PAYMENT_CAPTURED))

# The COD values reachable from cod_pending that can still move no further:
# the cash collected at the door, or refused when the parcel came back.
# Terminal = no declared outgoing edge, so a future COD edge out of a settled
# value widens this set instead of stranding it (the coupon-hold exclusion in
# inventory asks this set, never a restated pair).
COD_SETTLED_PAYMENT_STATUSES = frozenset(
    value
    for value in _reachable_payment_values("cod_pending")
    if not PAYMENT_ALLOWED_TRANSITIONS.get(value)
)

# The payment values a refund can land a captured payment on: every target of
# a declared edge out of the captured closure. DERIVED, NEVER LISTED - the
# refund seam asks the machine which moves exist (via
# payment_transition_allowed over this set) rather than restating the pair a
# new post-capture edge would silently outgrow.
REFUND_TARGET_PAYMENT_STATUSES = frozenset(
    target
    for source in _reachable_payment_values(PAYMENT_CAPTURED)
    for target in PAYMENT_ALLOWED_TRANSITIONS.get(source, set())
)

# status_for_payment needs a progression, not a set: one payment value spans
# several statuses, and the answer is the EARLIEST one it implies.
LIFECYCLE_SEQUENCE = ("pending", "confirmed", "shipped", "delivered", "cancelled")


def status_for_payment(payment_status: str) -> str | None:
    """The earliest lifecycle status whose payment dimension is ``payment_status``.

    The inverse of :func:`payment_for_status`, so a writer never names a status
    literal beside a payment value. ``None`` when no status implies that payment
    (the refund-dimension values), which callers must handle rather than assume
    a mapping exists.
    """
    for status in LIFECYCLE_SEQUENCE:
        if LEGACY_STATUS_DIMENSIONS.get(status, ("", ""))[0] == payment_status:
            return status
    return None


# Every legal transition appends an OrderStatusEvent naming the surface that
# performed it. The trigger vocabulary lives here beside the machine it audits:
# a new writer must pick one of these, so the trail cannot grow unregistered
# sources.
TRIGGER_ORDER_CREATE = "order_create"
TRIGGER_ADMIN_CHANGE_FORM = "admin_change_form"
TRIGGER_ADMIN_BULK_ACTION = "admin_bulk_action"
TRIGGER_PAYMENT_VERIFY = "payment_verify"
TRIGGER_ADMIN_API_FULFIL = "admin_api_fulfil"
TRIGGER_ADMIN_API_CANCEL = "admin_api_cancel"
# The failed-verify writer records from == to ('pending'), since the order
# status does not move on a failed attempt; the trigger names the failure.
TRIGGER_PAYMENT_FAILED = "payment_failed"
# Its own trigger, not TRIGGER_PAYMENT_VERIFY: the trail must name WHICH
# surface performed the transition.
TRIGGER_PAYMENT_WEBHOOK = "payment_webhook"

STATUS_EVENT_TRIGGERS = [
    (TRIGGER_ORDER_CREATE, "Order created"),
    (TRIGGER_ADMIN_CHANGE_FORM, "Admin change form"),
    (TRIGGER_ADMIN_BULK_ACTION, "Admin bulk action"),
    (TRIGGER_PAYMENT_VERIFY, "Payment verified"),
    (TRIGGER_ADMIN_API_FULFIL, "Admin fulfilment API"),
    (TRIGGER_ADMIN_API_CANCEL, "Admin cancel API"),
    (TRIGGER_PAYMENT_FAILED, "Payment verification failed"),
    (TRIGGER_PAYMENT_WEBHOOK, "Payment webhook"),
]

# Joint dimension guard: the (status, dimension value) pairs NO writer
# produces, refused at save() even when each dimension's own edge is legal on
# its own. Deliberately NOT LEGACY_STATUS_DIMENSIONS: that mapping is the 0012
# migration's reading, and several real states disagree with it by design - a
# held capture is pending+captured, a refunded shipment is delivered+refunded,
# COD runs confirmed+cod_pending, and an RTO lands delivered+cod_refused. Only
# combos every existing writer already refuses are listed, so the guard can
# never invent a refusal the writers do not already make.
JOINT_GUARD_RULES = {
    "cancelled": (
        (
            "payment_status",
            CAPTURED_MONEY_PAYMENT_STATUSES,
            "captured money is still held; refund it before cancelling",
        ),
        (
            "fulfilment_status",
            frozenset({"partially_fulfilled", "fulfilled"}),
            "a cancelled order cannot be fulfilled",
        ),
    ),
}


def joint_guard_failures(
    status: str,
    payment_status: str,
    fulfilment_status: str,
    stored: tuple[str, str, str] | None = None,
    *,
    held_for_refund: bool = False,
) -> list[str]:
    """Every NEW joint-combination reason for proposing this tuple.

    Each dimension's edge table says a move is legal on its own; this says the
    resulting tuple is not a state any writer produces. Empty list = clear.

    ``stored`` is the persisted ``(status, payment_status, fulfilment_status)``
    when there is one: a violation the row ALREADY had is not new, so a legacy
    row can still take a legal step WITHIN a forbidden combo - a partial refund
    on a cancelled order moves ``captured`` -> ``partially_refunded``, both
    "captured money", and must settle because the gateway already moved the
    money - while every move that ADDS a violation is refused.

    ``held_for_refund`` marks a save that records money already captured for
    return (``Order.held_for_refund_at``). A late capture landing on an
    ALREADY-cancelled order is a gateway fact, and recording it is the only
    way the refund seam can return it (admission requires captured money), so
    the payment dimension may enter captured money on such a row. The cancel
    direction is untouched: moving a row INTO ``cancelled`` while it holds
    captured money is still refused, held or not.
    """
    proposed = {
        "payment_status": payment_status,
        "fulfilment_status": fulfilment_status,
    }
    already_violated = set()
    already_cancelled = False
    if stored is not None:
        stored_status, stored_payment, stored_fulfilment = stored
        already_cancelled = stored_status == "cancelled" and status == "cancelled"
        persisted = {
            "payment_status": stored_payment,
            "fulfilment_status": stored_fulfilment,
        }
        already_violated = {
            (stored_status, dimension)
            for dimension, forbidden, _ in JOINT_GUARD_RULES.get(stored_status, ())
            if persisted[dimension] in forbidden
        }
    failures = []
    for dimension, forbidden, reason in JOINT_GUARD_RULES.get(status, ()):
        value = proposed[dimension]
        if value in forbidden and (status, dimension) not in already_violated:
            if dimension == "payment_status" and held_for_refund and already_cancelled:
                # A late capture on a cancelled order, recorded only so the
                # held-refund path can return it; the money is not kept
                # silently (the marker and the refund intent own it).
                continue
            failures.append(f"{dimension} is '{value}' ({reason})")
    return failures


# The names the payment gateway sends in its event header. An event outside
# this vocabulary is still RECORDED (the trail must never discard a delivery the
# provider says happened) - it simply moves nothing.
# Payment statuses a stranded capture can still be applied from.
STRANDED_PAYMENT_STATUSES = ("pending", "failed")

WEBHOOK_EVENT_CAPTURED = "payment.captured"
WEBHOOK_EVENT_AUTHORIZED = "payment.authorized"
WEBHOOK_EVENT_FAILED = "payment.failed"
WEBHOOK_EVENT_REFUNDED = "payment.refunded"
# Both spellings are the same fact: Razorpay's settled-refund event is
# "refund.processed" while "payment.refunded" is the payment-scoped name it
# documents, and accepting either means a provider rename cannot stop the trail.
WEBHOOK_EVENT_REFUND_DONE = "refund.processed"
WEBHOOK_EVENT_REFUND_FAILED = "refund.failed"
WEBHOOK_REFUND_EVENTS = frozenset({WEBHOOK_EVENT_REFUNDED, WEBHOOK_EVENT_REFUND_DONE})
