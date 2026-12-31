"""Celery task: polling fallback for carrier tracking (F2).

Webhook-primary, poll-fallback: each tick syncs every non-terminal
shipment that carries an AWB under an enabled adapter. Terminal means
delivered only -- the one state F1's sync refuses to move past; an
exception parcel can still recover in transit, so it keeps polling.
Beat registers this task only while Shiprocket is enabled (settings).
"""

import logging
from datetime import timedelta

from celery import shared_task
from celery.exceptions import MaxRetriesExceededError
from django.db.models import F
from django.utils import timezone

from orders.models import Refund

from .lifecycle import (
    BOOKING_IN_PROGRESS_PREFIX,
    BOOKING_NEEDS_ATTENTION_PREFIX,
    BOOKING_PERMANENT_ERRORS,
    BookingClaimLost,
    _parse_booking_note,
    book_intent_shipment,
    booking_failure_releases_claim,
    is_booking_intent,
    sync_shipment_tracking,
)
from .models import Shipment
from .provider import get_adapter_for_code, get_shipping_adapters

logger = logging.getLogger("shipping.tasks")

# Booking-task retry policy (v1 constants, no env): a transient carrier
# failure retries the whole walk with exponential backoff; exhaustion
# dead-letters onto the shipment row for staff (never a silent drop).
BOOKING_TASK_MAX_RETRIES = 5
BOOKING_TASK_BACKOFF_BASE_SECONDS = 30

# PR215-delta1: stuck-intent heal threshold (poll tick is 900s by default).
BOOKING_STUCK_SECONDS = 900
BOOKING_HEAL_BATCH = 50


@shared_task(
    name="shipping.tasks.book_shipment_task",
    bind=True,
    max_retries=BOOKING_TASK_MAX_RETRIES,
)
def book_shipment_task(self, shipment_pk):
    """Book one queued intent shipment with its carrier (worker side).

    Adapters are tried in configured order (PR212-delta1 fallthrough):
    the first success books exactly once and stops the walk. task:
    PR215-delta1 -- the intent is CAS-claimed per adapter BEFORE the
    carrier call; a definitive refusal/transient error-response falls
    through, an ambiguous outcome parks needs_attention (no fallthrough,
    no blind re-create); all-permanent dead-letters immediately, other
    all-fail retries back off on the SAME deterministic client ref.
    Re-runs after success are no-ops.
    """
    shipment = (
        Shipment.objects.select_related("order", "provider")
        .filter(pk=shipment_pk)
        .first()
    )
    if shipment is None:
        logger.error(
            "Booking task for missing shipment %s; nothing to book", shipment_pk
        )
        return None
    if not is_booking_intent(shipment):
        return shipment.pk
    # A cancelled order -- or one whose full amount is refunded or on its way
    # back (a refund leaves the order confirmed) -- must not produce a carrier
    # pickup. The stuck-intent heal asks again, so a failed refund books later.
    if (
        shipment.order.status == "cancelled"
        or shipment.order.payment_status == "refunded"
        or Refund.covers_total(shipment.order)
    ):
        logger.warning(
            "Booking task stands down for shipment %s: order %s is %s/%s",
            shipment.pk,
            shipment.order.pk,
            shipment.order.status,
            shipment.order.payment_status,
        )
        return shipment.pk
    adapters = [
        adapter for adapter in get_shipping_adapters() if getattr(adapter, "code", None)
    ]
    last_error = None
    saw_transient = False
    for adapter in adapters:
        # PR215-delta1: book_intent_shipment CAS-claims BEFORE the carrier
        # call; definitive failures release, ambiguous ones park the row.
        try:
            # The task result must stay JSON-encodable (result backend):
            # return the shipment pk, never the model instance.
            book_intent_shipment(shipment, adapter)
            return shipment.pk
        except BookingClaimLost:
            logger.warning(
                "Booking for shipment %s already claimed/parked; standing down",
                shipment.pk,
            )
            return shipment.pk
        except Exception as exc:
            last_error = exc
            if isinstance(exc, BOOKING_PERMANENT_ERRORS):
                logger.warning(
                    "Booking attempt via adapter %r refused for shipment %s; %s",
                    getattr(adapter, "code", None),
                    shipment.pk,
                    type(exc).__name__,
                    exc_info=True,
                )
                continue
            if booking_failure_releases_claim(exc):
                # Error RESPONSE received (503): booked nothing; safe retry.
                saw_transient = True
                logger.warning(
                    "Booking attempt via adapter %r failed for shipment %s; %s",
                    getattr(adapter, "code", None),
                    shipment.pk,
                    type(exc).__name__,
                    exc_info=True,
                )
                continue
            # Ambiguous: row already parked needs_attention by the claimer.
            logger.error(
                "Booking via adapter %r for shipment %s outcome unknown; "
                "parked needs_attention, staff must verify at carrier",
                getattr(adapter, "code", None),
                shipment.pk,
                exc_info=True,
            )
            return shipment.pk
    if adapters and not saw_transient and last_error is not None:
        # PR215-delta1 (P3b): every adapter permanently refused; no retry.
        _dead_letter(shipment, last_error)
        return shipment.pk
    return _retry_or_dead_letter(self, shipment, last_error)


def _retry_or_dead_letter(task, shipment, error):
    """Retry the booking walk, or dead-letter onto the intent row.

    Exhaustion is decided on the retry COUNT, not on catching
    ``MaxRetriesExceededError``: ``retry(exc=error)`` re-raises the
    supplied adapter error when retries run out, so catching only the
    Celery exception would strand the intent marked queued forever.
    """
    retries = getattr(task.request, "retries", 0) or 0
    if retries >= BOOKING_TASK_MAX_RETRIES:
        _dead_letter(shipment, error)
        return shipment.pk
    try:
        countdown = BOOKING_TASK_BACKOFF_BASE_SECONDS * (2**retries)
        raise task.retry(exc=error, countdown=countdown)
    except MaxRetriesExceededError:
        _dead_letter(shipment, error)
        return shipment.pk


def _dead_letter(shipment, error):
    """Park a never-booked intent for staff: note + ERROR, row untouched else."""
    if error is not None:
        logger.error(
            "Booking exhausted retries for shipment %s; left label_created "
            "without AWB for staff",
            shipment.pk,
            exc_info=(type(error), error, error.__traceback__),
        )
    else:
        logger.error(
            "Booking exhausted retries for shipment %s; left label_created "
            "without AWB for staff",
            shipment.pk,
        )
    note = f"booking failed: {type(error).__name__}: {error}"
    # task: PR215-delta2 -- append to the live note so staff edits survive.
    fresh = (
        Shipment.objects.filter(pk=shipment.pk)
        .values_list("internal_note", flat=True)
        .first()
    )
    base = fresh if fresh is not None else shipment.internal_note or ""
    shipment.internal_note = f"{base}\n{note}" if base else note
    shipment.save(update_fields=["internal_note", "updated_at"])


def _heal_stuck_booking_intents():
    """Re-enqueue queued intents stuck past threshold; park stale claims.

    task: PR215-delta1 (P3a) -- bounded: the CAS bump of ``updated_at`` makes
    each heal fire at most once per threshold window per intent, and a stale
    in-progress claim (crashed worker) goes needs_attention, never re-booked.
    """
    now = timezone.now()
    cutoff = now - timedelta(seconds=BOOKING_STUCK_SECONDS)
    healed = 0
    # task: PR215-delta2 -- queued marker may share the note with staff text
    # (or have been replaced by it); parse-verify in the loop, CAS on the
    # exact live note so a concurrent staff edit just skips this window.
    stuck = (
        Shipment.objects.filter(
            status=Shipment.Status.LABEL_CREATED,
            updated_at__lt=cutoff,
        )
        .filter(tracking_number=F("provider_order_id"))
        .exclude(internal_note__contains=BOOKING_IN_PROGRESS_PREFIX)
        .exclude(internal_note__contains=BOOKING_NEEDS_ATTENTION_PREFIX)
        .exclude(internal_note__contains="booking failed:")
        .order_by("pk")[:BOOKING_HEAL_BATCH]
    )
    for shipment in stuck:
        state, _code, _staff = _parse_booking_note(shipment.internal_note)
        if state not in (None, "queued"):
            continue
        bumped = Shipment.objects.filter(
            pk=shipment.pk, internal_note=shipment.internal_note
        ).update(updated_at=now)
        if not bumped:
            continue
        try:
            book_shipment_task.delay(shipment.pk)
            healed += 1
        except Exception:
            logger.exception(
                "Stuck-intent heal enqueue failed for shipment %s", shipment.pk
            )
    stale = (
        Shipment.objects.filter(
            status=Shipment.Status.LABEL_CREATED,
            internal_note__contains=BOOKING_IN_PROGRESS_PREFIX,
            updated_at__lt=cutoff,
        )
        .filter(tracking_number=F("provider_order_id"))
        .order_by("pk")[:BOOKING_HEAL_BATCH]
    )
    for shipment in stale:
        state, code, staff = _parse_booking_note(shipment.internal_note)
        if state != "in_progress" or not code:
            continue
        marker = f"{BOOKING_NEEDS_ATTENTION_PREFIX}{code}: stale claim"
        note = f"{marker}\n{staff}" if staff else marker
        parked = Shipment.objects.filter(
            pk=shipment.pk, internal_note=shipment.internal_note
        ).update(internal_note=note, updated_at=now)
        if parked:
            logger.error(
                "Stale booking claim for shipment %s parked needs_attention",
                shipment.pk,
            )
    return healed


@shared_task(name="shipping.tasks.poll_shipment_tracking")
def poll_shipment_tracking():
    """Sync tracking for every live AWB shipment; returns events appended."""
    appended_total = 0
    enabled_codes = [
        adapter.code for adapter in get_shipping_adapters() if adapter.code
    ]
    if not enabled_codes:
        return 0
    _heal_stuck_booking_intents()
    shipments = (
        Shipment.objects.select_related("provider")
        .filter(
            provider__code__in=enabled_codes,
            provider__is_active=True,
        )
        .exclude(tracking_number="")
        .exclude(status=Shipment.Status.DELIVERED)
        .order_by("pk")
    )
    for shipment in shipments:
        if is_booking_intent(shipment):
            # Placeholder tracking ref, not an AWB: the booking worker
            # owns this row until it lands a real tracking number.
            continue
        adapter = get_adapter_for_code(shipment.provider.code)
        if adapter is None:
            continue
        try:
            appended = sync_shipment_tracking(shipment, adapter)
        except Exception:
            logger.exception(
                "Tracking poll failed for shipment %s; will retry next tick",
                shipment.tracking_number,
            )
            continue
        appended_total += len(appended)
    return appended_total
