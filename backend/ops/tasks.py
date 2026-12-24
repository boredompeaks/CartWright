"""Celery tasks for the ops scheduled sweeps.

Each scheduled tick calls its management command, so beat and an operator's
manual run are one implementation.
"""

from celery import shared_task
from django.core.management import call_command

from .alerts import notify_intent_persist_failure
from .pressure_collect import collect_aggregate_drift, collect_load

_VERBOSITY = 0


@shared_task(name="ops.tasks.reconcile_payments")
def reconcile_payments():
    """Run the read-only local-vs-gateway reconciliation (one pass).

    The command raises on divergence or on an unreadable gateway, so a
    failing tick stays a failing task rather than a silent clean sweep.
    """
    call_command("reconcile_payments", verbosity=_VERBOSITY)


@shared_task(name="ops.tasks.collect_load_metrics")
def collect_load_metrics():
    """Refresh the connection and backlog gauges."""
    collect_load()


@shared_task(name="ops.tasks.collect_drift_metrics")
def collect_drift_metrics():
    """Refresh the variant aggregate drift gauge."""
    collect_aggregate_drift()


@shared_task(name="ops.tasks.send_notification_persist_failure_alert")
def send_notification_persist_failure_alert(event_type, reason):
    """Mail the intent-persist-failure alert from the worker.

    The failure has no row to replay, and a public request path must never
    send SMTP inline, so the request path only queues this task.
    """
    return notify_intent_persist_failure(event_type, reason)


def queue_notification_persist_failure_alert(event_type, reason):
    """Queue the persist-failure alert; the request path's only dispatch."""
    return send_notification_persist_failure_alert.delay(event_type, reason)
