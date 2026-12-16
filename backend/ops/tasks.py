"""Celery tasks for the ops scheduled sweeps.

Each scheduled tick calls its management command, so beat and an operator's
manual run are one implementation.
"""

from celery import shared_task
from django.core.management import call_command

_VERBOSITY = 0


@shared_task(name="ops.tasks.reconcile_payments")
def reconcile_payments():
    """Run the read-only local-vs-gateway reconciliation (one pass).

    The command raises on divergence or on an unreadable gateway, so a
    failing tick stays a failing task rather than a silent clean sweep.
    """
    call_command("reconcile_payments", verbosity=_VERBOSITY)
