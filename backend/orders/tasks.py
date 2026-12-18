"""Celery tasks for the order money-path drains.

Each scheduled tick calls the management command, so the beat and an
operator's manual run are one implementation.
"""

from celery import shared_task
from django.conf import settings
from django.core.management import call_command

from common.db_timeouts import money_path_budget
from ops import alerts

from .held_refund_worker import execute_held_capture_refund

_VERBOSITY = 0


@shared_task(name="orders.tasks.drain_recorded_captures")
@money_path_budget
def drain_recorded_captures() -> None:
    """Replay captures recorded during maintenance (one pass).

    Afterwards, any capture still recorded past the backlog threshold (a
    poison row, or maintenance still on) surfaces through the ops alert
    channel instead of ageing silently in the replay queue.
    """
    call_command("drain_recorded_captures", verbosity=_VERBOSITY)
    alerts.check_recorded_capture_backlog()


@shared_task(name="orders.tasks.drain_recorded_refunds")
@money_path_budget
def drain_recorded_refunds() -> None:
    """Book refund deliveries recorded but never reconciled (one pass)."""
    call_command("drain_recorded_refunds", verbosity=_VERBOSITY)


@shared_task(name="orders.tasks.issue_held_capture_refund")
@money_path_budget
def issue_held_capture_refund(order_pk: int | None, gateway_payment_id: str) -> None:
    """Settle one reserved held-capture auto-refund intent (worker side)."""
    execute_held_capture_refund(order_pk, gateway_payment_id)


@shared_task(name="orders.tasks.reconcile_held_capture_refunds")
@money_path_budget
def reconcile_held_capture_refunds() -> None:
    """Re-enqueue stranded held-capture intents (one pass, heal tick)."""
    call_command("reconcile_held_capture_refunds", verbosity=_VERBOSITY)


@shared_task(name="orders.tasks.heal_stranded_captures")
@money_path_budget
def heal_stranded_captures() -> None:
    """Resolve captured money stuck on a pending order (one pass, D2)."""
    call_command("heal_stranded_captures", verbosity=_VERBOSITY)


@shared_task(name="orders.tasks.sweep_refund_reservations")
@money_path_budget
def sweep_refund_reservations() -> None:
    """Settle lapsed PENDING refund reservations as FAILED (one pass)."""
    call_command("sweep_refund_reservations", verbosity=_VERBOSITY)


@shared_task(name="orders.tasks.purge_payment_events")
def purge_payment_events() -> None:
    """Delete payment events past the configured retention window."""
    call_command(
        "purge_payment_events",
        days=settings.PAYMENT_EVENT_RETENTION_DAYS,
        verbosity=_VERBOSITY,
    )
