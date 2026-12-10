"""Celery tasks for the order money-path drains.

Each scheduled tick calls the management command, so the beat and an
operator's manual run are one implementation.
"""

from celery import shared_task
from django.core.management import call_command

_VERBOSITY = 0


@shared_task(name="orders.tasks.drain_recorded_captures")
def drain_recorded_captures():
    """Replay captures recorded during maintenance (one pass)."""
    call_command("drain_recorded_captures", verbosity=_VERBOSITY)
