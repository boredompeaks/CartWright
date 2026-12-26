"""Durable healer for stranded captures (defect D2, parent #86).

A payment verify that dies after the gateway captured the money rolls back
whole: the order stays pending, unbound, and the only writer that could have
finished it is the ``payment.captured`` webhook. When that delivery is missed
there is no server-side actor left, and ``reconcile_payments`` is detect-only
by design. This module is that actor.

The invariant is the owner primitive: exactly one writer can resolve a
stranded capture, and it may never double-sell, double-refund or double-bind.
Each candidate is driven through the SAME locked, gated capture path the
webhook uses (:func:`orders.webhooks._apply_captured` over
:func:`orders.inventory.commit_order_sale`), so every money-proof gate and the
sale writer's captured-state idempotency apply unchanged:

- if the sale can legally commit, the order becomes paid exactly once;
- if it cannot (cancelled order, no stock, no coupon slot), the handler binds
  the capture held-for-refund through ``bind_held_capture`` - never dropped;
- a capture that cannot even be bound (amount/currency mismatch, provider
  unreadable) is alerted loudly.

Candidates come from two bounded sources. Local evidence is cheap: a recorded
or refused ``payment.captured`` event, or a bound gateway payment id. A capture
whose webhook was missed has no local row at all, so the remaining source asks
the provider for the payments of that gateway order - bounded by an age
window, a per-run probe budget and a cooldown cache, and only when gateway
credentials are configured. Every applied payment gets a deterministic
``PaymentEvent`` (the per-payment dedupe key), so a second run - or a late
webhook for the same payment - resumes that row instead of moving money again.
"""

import hashlib
import logging
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from common.models import AuditEvent
from ops import alerts

from ._deadlock import with_deadlock_retries
from .maintenance import maintenance_active
from .models import Order, PaymentEvent, Refund
from .provider import (
    ProviderPaymentNotFound,
    ProviderUnavailable,
    get_provider_adapter,
    list_payments_for_order,
)
from .recorded_refunds import _store_money
from .state import (
    CAPTURED_SALE_PAYMENT_STATUSES,
    PAYMENT_CAPTURED,
    PAYMENT_METHOD_PREPAID,
    STRANDED_PAYMENT_STATUSES,
    WEBHOOK_EVENT_CAPTURED,
    WEBHOOK_REFUND_EVENTS,
    payment_transition_allowed,
)
from .webhooks import (
    _apply_captured,
    _dedup_key,
    _entity,
    _minimised_payload,
    replay_recorded_event,
)

logger = logging.getLogger(__name__)

# The event id prefix makes healer-created rows readable in the payment-event
# trail; the rest of the id is the gateway payment id (hashed when it would
# overflow the column), so one payment can only ever own one row.
HEALER_EVENT_PREFIX = "healer:"
PROBE_CACHE_PREFIX = "strand-healer:probe:"
# Restart-safe rotation over the eligible window: without it a full page of
# cooled abandoned checkouts would hide newer captures forever.
PROBE_CURSOR_KEY = "strand-healer:cursor"
# One re-drive per refused event per cooldown: a refusal the maintenance gate
# left unbound is retried after reopening, without an every-tick audit storm.
RETRY_CACHE_PREFIX = "strand-healer:retry:"

# Order statuses a stranded capture can still be resolved on: an open order,
# or a cancelled one whose captured money must become a held refund.
STRANDED_ORDER_STATUSES = ("pending", "cancelled")
# Gateway payment statuses that are a capture fact. Anything else (created,
# authorized, failed) has moved no money yet; the webhook owns it.
CAPTURED_GATEWAY_STATUS = "captured"

RESOLUTION_SOLD = "sold"
RESOLUTION_HELD = "held"
RESOLUTION_UNRESOLVED = "unresolved"
RESOLUTION_DEFERRED = "deferred"
RESOLUTION_NOOP = "noop"


@dataclass(frozen=True)
class Resolution:
    """What one candidate turned out to be. ``kind`` is the metric bucket."""

    kind: str
    gateway_payment_id: str = ""
    reason: str = ""


@dataclass
class HealSummary:
    """One pass's counts, logged as the healer's metrics line."""

    scanned: int = 0
    local_events: int = 0
    probed: int = 0
    sold: int = 0
    held: int = 0
    unresolved: int = 0
    deferred: int = 0
    noop: int = 0
    probe_failed: int = 0
    skipped: int = 0
    failed: int = 0
    probe_payments: int = 0

    def record(self, resolution):
        if resolution.kind == RESOLUTION_SOLD:
            self.sold += 1
        elif resolution.kind == RESOLUTION_HELD:
            self.held += 1
        elif resolution.kind == RESOLUTION_UNRESOLVED:
            self.unresolved += 1
        elif resolution.kind == RESOLUTION_DEFERRED:
            self.deferred += 1
        else:
            self.noop += 1

    def as_dict(self):
        return {key: value for key, value in self.__dict__.items() if value}


class _ProbeBudget:
    """Provider reads one pass may make, shared by every read path."""

    def __init__(self, limit):
        self.left = limit
        self.blocked = False

    def take(self):
        if self.left <= 0:
            self.blocked = True
            return False
        self.left -= 1
        return True


def _healer_event_id(gateway_payment_id):
    """Deterministic event id for one gateway payment, column-bounded."""
    raw = f"{HEALER_EVENT_PREFIX}{gateway_payment_id}"
    width = PaymentEvent._meta.get_field("event_id").max_length
    if len(raw) <= width:
        return raw
    digest = hashlib.sha256(str(gateway_payment_id).encode("utf-8")).hexdigest()
    return f"{HEALER_EVENT_PREFIX}{digest}"[:width]


def _capture_body(record):
    """The webhook-shaped body for one provider payment record.

    Deliberately the same shape a signed ``payment.captured`` delivery has:
    the handler reads only this entity, and the derived dedup key is then
    identical to the real delivery's, so the two cannot both own a row.
    """
    return {
        "entity": "event",
        "event": WEBHOOK_EVENT_CAPTURED,
        "payload": {
            "payment": {
                "entity": {
                    "entity": "payment",
                    "id": record.id,
                    "amount": record.amount_minor,
                    "currency": record.currency,
                    "order_id": record.gateway_order_id,
                    "captured": True,
                    "status": record.status,
                }
            }
        },
    }


def _payment_id_from_body(body):
    return str(_entity(body, "payment").get("id") or "")


def _probe_cache_key(order_pk):
    return f"{PROBE_CACHE_PREFIX}{order_pk}"


def _probe_cooling(order_pk):
    return cache.get(_probe_cache_key(order_pk)) is not None


def _cool_probe(order_pk):
    cache.set(
        _probe_cache_key(order_pk),
        True,
        timeout=settings.STRAND_HEAL_PROBE_COOLDOWN_SECONDS,
    )


def _provider_ready():
    """Whether a gateway read is possible at all (keys configured)."""
    return bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET)


def _candidate_orders(now):
    """Pending-payment orders this pass may examine, in pk (creation) order.

    ``payment_status`` stays in the pre-capture set, so an order already sold
    or already held for refund is never a candidate - the replay of those is
    the handler's own idempotent no-op, not this sweep's work. The age window
    bounds only the PROVIDER PROBE: an order with local capture evidence (a
    captured event or a bound payment id) stays eligible at any age, because
    healing it costs no gateway call and a maintenance refusal must not age
    out before it can be replayed. The caller advances the rotation cursor.

    ``created_at__lte=newest`` still applies to every row: a just-created
    order is left to the verify/webhook that is handling it right now.
    """
    newest = now - timedelta(seconds=settings.STRAND_HEAL_MIN_AGE_SECONDS)
    oldest = now - timedelta(seconds=settings.STRAND_HEAL_MAX_AGE_SECONDS)
    captured_event = PaymentEvent.objects.filter(
        order=OuterRef("pk"),
        event_type=WEBHOOK_EVENT_CAPTURED,
    ).exclude(gateway_payment_id="")
    waiting_capture = PaymentEvent.waiting_captures().filter(
        claimed_order_id=OuterRef("razorpay_order_id")
    )
    eligible = (
        Order.objects.filter(
            status__in=STRANDED_ORDER_STATUSES,
            payment_status__in=STRANDED_PAYMENT_STATUSES,
            payment_method=PAYMENT_METHOD_PREPAID,
            created_at__lte=newest,
        )
        .filter(
            Q(created_at__gte=oldest)
            | (Q(razorpay_payment_id__isnull=False) & ~Q(razorpay_payment_id=""))
            | Exists(captured_event)
            | Exists(waiting_capture)
        )
        .exclude(razorpay_order_id__isnull=True)
        .exclude(razorpay_order_id="")
        .order_by("pk")
    )
    limit = settings.STRAND_HEAL_SCAN_BATCH
    cursor = cache.get(PROBE_CURSOR_KEY)
    if cursor:
        page = list(eligible.filter(pk__gt=cursor)[:limit])
        if page:
            return page
        # The rotation passed the window (healed, aged out or deleted): wrap.
    return list(eligible[:limit])


def _local_evidence(order):
    """The cheapest capture evidence on this order, or ``None``.

    A ``payment.captured`` event is the provider's own signed fact. A bound
    gateway payment id is the local record of one. No provider call is made
    here; the caller decides whether one is needed.
    """
    # First: an older linked event must not shadow money still unapplied.
    waiting = list(
        PaymentEvent.waiting_captures()
        .filter(claimed_order_id=order.razorpay_order_id)
        .order_by("id")
        .values_list("gateway_payment_id", flat=True)
    )
    if waiting:
        return ("waiting", waiting)
    event = (
        order.payment_events.filter(
            event_type=WEBHOOK_EVENT_CAPTURED,
        )
        .exclude(gateway_payment_id="")
        .order_by("id")
        .first()
    )
    if event is not None:
        if event.outcome == PaymentEvent.Outcome.RECORDED:
            return ("replay", event)
        if event.outcome == PaymentEvent.Outcome.REFUSED:
            return ("refused", event)
        return ("applied", event)
    if order.razorpay_payment_id:
        return ("payment_id", order.razorpay_payment_id)
    return None


def _resolution_for(order_pk, *, gateway_payment_id, outcome=None):
    """Classify the committed order state after a handler ran (or stood)."""
    order = Order.objects.get(pk=order_pk)
    if (
        order.razorpay_payment_id
        and gateway_payment_id
        and order.razorpay_payment_id != gateway_payment_id
    ):
        # A second gateway payment for one order: the first owns the order,
        # so this money is captured but unattached - always loud.
        return Resolution(
            RESOLUTION_UNRESOLVED,
            gateway_payment_id,
            f"order is bound to another payment ({order.razorpay_payment_id})",
        )
    if order.payment_status in CAPTURED_SALE_PAYMENT_STATUSES:
        if order.payment_status == "refunded":
            return Resolution(RESOLUTION_NOOP, gateway_payment_id, "already refunded")
        if order.held_for_refund_at is not None:
            return Resolution(
                RESOLUTION_HELD,
                gateway_payment_id,
                f"captured money held for refund ({order.payment_status})",
            )
        if order.status in ("confirmed", "shipped", "delivered"):
            return Resolution(RESOLUTION_SOLD, gateway_payment_id, order.status)
        return Resolution(
            RESOLUTION_UNRESOLVED,
            gateway_payment_id,
            f"captured but order is {order.status}",
        )
    if outcome == PaymentEvent.Outcome.RECORDED:
        return Resolution(
            RESOLUTION_DEFERRED, gateway_payment_id, "recorded for replay"
        )
    if outcome == PaymentEvent.Outcome.APPLIED:
        return Resolution(
            RESOLUTION_UNRESOLVED,
            gateway_payment_id,
            "handler applied but the order is not captured",
        )
    return Resolution(
        RESOLUTION_UNRESOLVED,
        gateway_payment_id,
        f"capture not bound (payment {order.payment_status})",
    )


def _alert(resolution, order_pk):
    """Loud operator alert; log-only dispatch never breaks the sweep."""
    try:
        alerts.notify_stranded_capture(
            order_pk,
            resolution.gateway_payment_id,
            resolution.kind,
            resolution.reason,
        )
    except Exception:
        logger.exception(
            "Strand healer alert failed for order %s (payment %s)",
            order_pk,
            resolution.gateway_payment_id,
        )


def _record_resolution(order_pk, event, resolution):
    """One audit row per healer resolution; the event row is the dedupe."""
    AuditEvent.record(
        AuditEvent.EventType.PAYMENT_STRAND_HEALED,
        order=Order.objects.get(pk=order_pk),
        detail={
            "event_id": event.event_id,
            "gateway_order_id": event.payload.get("payload", {})
            .get("payment", {})
            .get("entity", {})
            .get("order_id"),
            "gateway_payment_id": resolution.gateway_payment_id,
            "resolution": resolution.kind,
            "reason": resolution.reason,
            "outcome": event.outcome,
        },
    )


def _record_and_alert(summary, resolution, order_pk):
    """Count one resolution and alert on the shapes a human must see."""
    summary.record(resolution)
    if resolution.kind in (RESOLUTION_HELD, RESOLUTION_UNRESOLVED):
        _alert(resolution, order_pk)


def _can_retry_refused(order, event):
    """Whether a refused capture may be re-driven now.

    The shape is the same one the capture handler binds held for: this order
    still owns the money transition, has no other gateway payment, and the
    stored signed payload says the entity was captured. The handler re-runs
    every gate anyway; this only avoids retrying rows it would refuse for a
    reason that cannot have changed.
    """
    return (
        bool(event.gateway_payment_id)
        and not order.razorpay_payment_id
        and order.payment_method == PAYMENT_METHOD_PREPAID
        and payment_transition_allowed(order.payment_status, PAYMENT_CAPTURED)
        and _entity(event.payload, "payment").get("status") == "captured"
    )


def _retry_refused_capture(order, event, summary, budget):
    """Re-drive a refused capture once per cooldown through the SAME handler.

    A capture can be refused while the store is closed after passing every
    money gate: the bind is blocked, the refusal is terminal, and nothing
    revisits it. Re-opening the event row as ``RECORDED`` and replaying it is
    the existing replay path - the order lock and the handler's gates decide
    again, so the bind still happens at most once. Sets ``budget.blocked`` when
    the confirming provider read had no budget left.
    """
    marker = f"{RETRY_CACHE_PREFIX}{event.event_id}"
    if not cache.add(marker, True, timeout=settings.STRAND_HEAL_PROBE_COOLDOWN_SECONDS):
        resolution = _resolution_for(
            order.pk,
            gateway_payment_id=event.gateway_payment_id,
            outcome=event.outcome,
        )
        _record_and_alert(summary, resolution, order.pk)
        return
    # The stored payload is the capture AS SENT. Before binding it held, read
    # the payment's CURRENT state: an out-of-band refund with a missed webhook
    # must not be re-bound as refundable, or a later auto-refund could pay the
    # customer twice.
    if not _provider_ready():
        _record_and_alert(
            summary,
            Resolution(
                RESOLUTION_UNRESOLVED,
                event.gateway_payment_id,
                "cannot confirm the gateway payment before retry",
            ),
            order.pk,
        )
        return
    if not budget.take():
        # No provider read happened: release the cooldown so the next pass
        # resumes at this event instead of waiting out a window it never used.
        cache.delete(marker)
        return
    try:
        record = get_provider_adapter().fetch_payment_record(event.gateway_payment_id)
    except ProviderPaymentNotFound:
        _record_and_alert(
            summary,
            Resolution(
                RESOLUTION_UNRESOLVED,
                event.gateway_payment_id,
                "gateway no longer has this payment",
            ),
            order.pk,
        )
        return
    except ProviderUnavailable as exc:
        _record_and_alert(
            summary,
            Resolution(
                RESOLUTION_UNRESOLVED,
                event.gateway_payment_id,
                f"gateway unreadable before retry: {exc}",
            ),
            order.pk,
        )
        return
    if _already_refunded(record):
        refunded_minor, _refund_status = _refunded_minor(record)
        recorded_minor = _recorded_refund_minor(order, event.gateway_payment_id)
        # A cancelled order can never be sold, so the held bind is its only
        # disposition - and the bind books every recorded refund under the
        # order lock before the auto-refund hook sizes the remainder. Bind
        # only when the gateway's refunded figure is exactly the recorded
        # deliveries: otherwise the gateway returned money this store cannot
        # account for, and rebinding would expose a false refundable balance.
        accountable = (
            order.status == "cancelled"
            and refunded_minor > 0
            and recorded_minor is not None
            and recorded_minor == refunded_minor
        )
        if not accountable:
            _record_and_alert(
                summary,
                Resolution(
                    RESOLUTION_UNRESOLVED,
                    event.gateway_payment_id,
                    "gateway payment already refunded; not rebinding",
                ),
                order.pk,
            )
            return
    if str(record.id or "") != str(event.gateway_payment_id or "") or str(
        record.gateway_order_id or ""
    ) != str(order.razorpay_order_id or ""):
        _record_and_alert(
            summary,
            Resolution(
                RESOLUTION_UNRESOLVED,
                event.gateway_payment_id,
                "gateway payment no longer binds to this order",
            ),
            order.pk,
        )
        return
    try:
        with transaction.atomic():
            locked = PaymentEvent.objects.select_for_update().get(pk=event.pk)
            if locked.outcome != PaymentEvent.Outcome.REFUSED:
                return
            locked.outcome = PaymentEvent.Outcome.RECORDED
            locked.save(update_fields=["outcome"])
            outcome = replay_recorded_event(locked, gateway_checked=True)
    except Exception:
        # The marker is refreshed later; a rolled-back attempt changed nothing.
        cache.delete(marker)
        raise
    event.refresh_from_db()
    resolution = _resolution_for(
        order.pk,
        gateway_payment_id=event.gateway_payment_id,
        outcome=outcome,
    )
    if resolution.kind in (
        RESOLUTION_SOLD,
        RESOLUTION_HELD,
        RESOLUTION_UNRESOLVED,
    ):
        _record_resolution(order.pk, event, resolution)
    _record_and_alert(summary, resolution, order.pk)
    return


def _resume_existing(event, order_pk, gateway_checked=False):
    """Continue a row another run (or the real webhook) already owns."""
    if event.outcome == PaymentEvent.Outcome.RECORDED:
        outcome = replay_recorded_event(event, gateway_checked=gateway_checked)
        resolution = _resolution_for(
            order_pk,
            gateway_payment_id=event.gateway_payment_id,
            outcome=outcome,
        )
        event.refresh_from_db()
        if resolution.kind in (
            RESOLUTION_SOLD,
            RESOLUTION_HELD,
            RESOLUTION_UNRESOLVED,
        ):
            _record_resolution(order_pk, event, resolution)
        return resolution
    resolution = _resolution_for(
        order_pk,
        gateway_payment_id=event.gateway_payment_id,
        outcome=event.outcome,
    )
    if resolution.kind == RESOLUTION_UNRESOLVED:
        # A terminal refusal left the order unbound: nothing will move it
        # without an operator, so this is exactly the loud case.
        return resolution
    # A terminal row another run (or the real webhook) already owns: this
    # pass changed nothing, whatever shape it left behind.
    return Resolution(RESOLUTION_NOOP, resolution.gateway_payment_id, "already owned")


def _apply_capture_once(order, body):
    """One attempt: insert-or-adopt the per-payment row, then run the handler."""
    dedup_key = _dedup_key(body)
    gateway_payment_id = _payment_id_from_body(body)
    event_id = _healer_event_id(gateway_payment_id)
    with transaction.atomic():
        existing = (
            PaymentEvent.objects.filter(dedup_key=dedup_key).first()
            or PaymentEvent.objects.filter(event_id=event_id).first()
        )
        if existing is not None:
            return _resume_existing(existing, order.pk, gateway_checked=True)
        event = PaymentEvent.objects.create(
            event_id=event_id,
            dedup_key=dedup_key,
            event_type=WEBHOOK_EVENT_CAPTURED,
            payload=_minimised_payload(body),
        )
        event.outcome = _apply_captured(event, body)
        event.save(update_fields=["outcome", "order", "amount", "gateway_payment_id"])
        resolution = _resolution_for(
            order.pk,
            gateway_payment_id=gateway_payment_id,
            outcome=event.outcome,
        )
        _record_resolution(order.pk, event, resolution)
        return resolution


def _apply_capture(order, body):
    """Apply one capture idempotently, retrying the whole attempt on deadlock."""
    try:
        return with_deadlock_retries(_apply_capture_once, order, body)
    except IntegrityError:
        # A concurrent run won the unique insert; its committed row is the
        # one to resume. Anything else re-raises untouched.
        dedup_key = _dedup_key(body)
        event = PaymentEvent.objects.filter(dedup_key=dedup_key).first()
        if event is None:
            raise
        return with_deadlock_retries(_resume_existing, event, order.pk, True)


def _handle_local(order, evidence, summary, budget):
    """Resolve from local evidence without asking the provider.

    Returns ``False`` when the evidence needs a provider read this pass cannot
    afford, so the caller stops with the cursor still before this order.
    """
    kind, value = evidence
    if kind == "waiting":
        for payment_id in value:
            resolution = _heal_known_payment(order, payment_id, summary, budget)
            if resolution is None:
                return False
            summary.local_events += 1
            _record_and_alert(summary, resolution, order.pk)
        return True
    if kind == "replay":
        summary.local_events += 1
        _record_and_alert(summary, _resume_existing(value, order.pk), order.pk)
        return True
    if kind in ("refused", "applied"):
        summary.local_events += 1
        resolution = _resolution_for(
            order.pk,
            gateway_payment_id=value.gateway_payment_id,
            outcome=value.outcome,
        )
        if (
            kind == "refused"
            and resolution.kind == RESOLUTION_UNRESOLVED
            and _can_retry_refused(order, value)
        ):
            _retry_refused_capture(order, value, summary, budget)
            return not budget.blocked
        _record_and_alert(summary, resolution, order.pk)
        return True
    # "payment_id": the local row names the gateway payment, so a provider
    # read can confirm it without the order-payments listing.
    resolution = _heal_known_payment(order, value, summary, budget)
    if resolution is None:
        return False
    summary.local_events += 1
    _record_and_alert(summary, resolution, order.pk)
    return True


def _heal_known_payment(order, payment_id, summary, budget):
    """Confirm a locally named payment at the provider and drive the handler.

    Returns ``None`` when this pass has no provider read left.
    """
    if not _provider_ready():
        return Resolution(RESOLUTION_NOOP, payment_id, "provider not configured")
    adapter = get_provider_adapter()
    if not payment_id:
        return Resolution(RESOLUTION_NOOP, "", "no gateway payment id")
    if not budget.take():
        return None
    try:
        record = adapter.fetch_payment_record(payment_id)
    except ProviderPaymentNotFound:
        return Resolution(
            RESOLUTION_UNRESOLVED, str(payment_id), "provider has no such payment"
        )
    except ProviderUnavailable as exc:
        summary.probe_failed += 1
        return Resolution(
            RESOLUTION_UNRESOLVED, str(payment_id), f"provider unavailable: {exc}"
        )
    return _apply_record(order, record)


def _refunded_minor(record):
    """Provider-reported refunded minor units and refund status, bounded."""
    raw = record.raw if isinstance(record.raw, dict) else {}
    amount = raw.get("amount_refunded")
    if isinstance(amount, bool) or not isinstance(amount, int):
        amount = 0
    status = raw.get("refund_status")
    return amount, status if isinstance(status, str) else ""


def _already_refunded(record):
    """Whether the gateway says some or all of this payment went back.

    ``status`` alone is not enough: Razorpay keeps ``captured`` on a partially
    refunded payment and reports the refund beside it.
    """
    refunded_minor, refund_status = _refunded_minor(record)
    return (
        refunded_minor > 0
        or refund_status in ("partial", "full")
        or record.status in ("refunded", "partially_refunded")
    )


def _recorded_refund_minor(order, gateway_payment_id):
    """Sum of the bare recorded refunds the ledger can actually book, or None.

    These are provider refunds the store received but could not book because
    the payment was never attached to its order. Both refund event spellings
    can report one refund, so deliveries are deduped by the provider refund id
    and a later complete notice fills in a missing amount. ``None`` means some
    delivery cannot be booked (no id, no amount, oversized id, wrong currency,
    amount the ledger cannot store): the gateway figure is then unprovable and
    the caller must fail closed rather than expose a balance it cannot back.
    """
    seen = {}
    events = PaymentEvent.objects.filter(
        event_type__in=WEBHOOK_REFUND_EVENTS,
        gateway_payment_id=gateway_payment_id,
        outcome=PaymentEvent.Outcome.RECORDED,
    ).order_by("id")
    for event in events:
        entity = _entity(event.payload, "refund")
        refund_id = str(entity.get("id") or "")
        amount = entity.get("amount")
        currency = entity.get("currency")
        if not refund_id:
            return None
        if len(refund_id) > Refund._meta.get_field("gateway_refund_id").max_length:
            return None
        if currency and currency != order.currency:
            return None
        # The reconciler's own storage rule decides bookability; the sum
        # stays in the provider's minor units the gateway figure is in.
        storable = _store_money(amount, order.currency) is not None
        if refund_id not in seen or (seen[refund_id] is None and storable):
            seen[refund_id] = amount if storable else None
    if not seen or any(amount is None for amount in seen.values()):
        return None
    return sum(seen.values())


def _apply_record(order, record):
    """Run one provider payment record through the shared capture path."""
    if str(record.gateway_order_id or "") != str(order.razorpay_order_id or ""):
        return Resolution(
            RESOLUTION_UNRESOLVED,
            str(record.id or ""),
            "provider payment belongs to another order",
        )
    if _already_refunded(record):
        # The gross amount still reads "captured", but part of it is already
        # back with the customer: committing the sale would sell goods the
        # customer no longer paid for, and the local refund ledger may not
        # even know about the gateway refund yet.
        refunded_minor, refund_status = _refunded_minor(record)
        # Settle a waiting row, or it would block cancelling this order.
        PaymentEvent.waiting_captures().filter(
            claimed_order_id=order.razorpay_order_id, gateway_payment_id=record.id
        ).update(order=order, outcome=PaymentEvent.Outcome.REFUSED)
        return Resolution(
            RESOLUTION_UNRESOLVED,
            str(record.id or ""),
            f"gateway payment already refunded (amount_refunded={refunded_minor}, "
            f"refund_status={refund_status!r})",
        )
    if record.status != CAPTURED_GATEWAY_STATUS:
        return Resolution(
            RESOLUTION_NOOP,
            str(record.id or ""),
            f"gateway status {record.status!r} is not a capture",
        )
    return _apply_capture(order, _capture_body(record))


def _probe_order(order, adapter, summary):
    """Ask the adapter for this order's payments, then heal each capture."""
    summary.probed += 1
    try:
        records = list_payments_for_order(adapter, order.razorpay_order_id)
    except ProviderPaymentNotFound:
        _cool_probe(order.pk)
        return
    except ProviderUnavailable as exc:
        summary.probe_failed += 1
        resolution = Resolution(
            RESOLUTION_UNRESOLVED,
            "",
            f"provider listing unavailable: {exc}",
        )
        _alert(resolution, order.pk)
        return
    _cool_probe(order.pk)
    if not records:
        return
    # Refunded money is reported first and never takes a capture slot: a
    # partially refunded attempt stays "captured" at the gateway, so slicing
    # before this check would let it crowd out the one clean capture.
    refunded = [record for record in records if _already_refunded(record)]
    for record in refunded:
        _record_and_alert(
            summary,
            Resolution(
                RESOLUTION_UNRESOLVED,
                str(record.id or ""),
                "gateway payment already refunded while the order is unpaid",
            ),
            order.pk,
        )
    captured = [
        record
        for record in records
        if record.status == CAPTURED_GATEWAY_STATUS and record not in refunded
    ]
    summary.probe_payments += len(captured)
    capped = settings.STRAND_HEAL_MAX_PAYMENTS_PER_ORDER
    for record in captured[:capped]:
        _record_and_alert(summary, _apply_record(order, record), order.pk)
    for record in captured[capped:]:
        # Never silently drop a capture: the cap bounds the work, not the
        # report. A human decides what the extra gateway money is.
        _record_and_alert(
            summary,
            Resolution(
                RESOLUTION_UNRESOLVED,
                str(record.id or ""),
                "captured payment beyond the per-order cap; not driven",
            ),
            order.pk,
        )


def heal_stranded_captures(*, now=None):
    """One healer pass; returns the :class:`HealSummary` (also its metrics).

    Safe to run concurrently with itself, with the verify view and with the
    webhook: every writer serializes on the order row and the sale writer's
    captured-state guard is the exactly-once backstop.
    """
    now = now or timezone.now()
    summary = HealSummary()
    if maintenance_active():
        # Same no-op switch as the scheduled drains: a capture recorded now
        # is replayed when the store reopens, and a cancelled order's bind
        # would be refused rather than deferred.
        summary.deferred += 1
        logger.info("strand healer deferred: the store is in maintenance")
        return summary

    adapter = get_provider_adapter() if _provider_ready() else None
    budget = _ProbeBudget(
        settings.STRAND_HEAL_PROBE_BATCH if adapter is not None else 0
    )
    examined_upto = None
    for order in _candidate_orders(now):
        summary.scanned += 1
        try:
            evidence = _local_evidence(order)
            if evidence is not None:
                if not _handle_local(order, evidence, summary, budget):
                    summary.skipped += 1
                    break
                examined_upto = order.pk
                continue
            if _probe_cooling(order.pk):
                summary.skipped += 1
                examined_upto = order.pk
                continue
            if not budget.take():
                # Stop BEFORE this order: the saved cursor resumes here, so a
                # later pass cannot rotate past a capture that was never
                # probed just because an earlier page used the budget.
                summary.skipped += 1
                break
            _probe_order(order, adapter, summary)
            examined_upto = order.pk
        except Exception:
            # One contended or broken order must not stop the sweep; the
            # next tick retries it and the alert names it.
            summary.failed += 1
            logger.exception("strand healer failed for order %s", order.pk)
            _alert(
                Resolution(RESOLUTION_UNRESOLVED, "", "healer raised"),
                order.pk,
            )
            examined_upto = order.pk
    if examined_upto is not None:
        cache.set(PROBE_CURSOR_KEY, examined_upto, timeout=None)
    logger.info("strand healer metrics %s", summary.as_dict())
    return summary
