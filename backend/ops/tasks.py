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


@shared_task(name="ops.tasks.node_heartbeat_sweep")
def node_heartbeat_sweep():
    """Prune stale serving-node heartbeats (beat tick, ~15m).

    This worker-side sweep never records a heartbeat for itself: only
    serving app nodes (web replicas) write ``NodeHeartbeat`` rows, so
    Celery worker/beat are never counted as extra seats.
    """
    from .entitlement import active_node_count, prune_stale_heartbeats

    prune_stale_heartbeats()
    return active_node_count()


@shared_task(name="ops.tasks.send_telemetry_beat")
def send_telemetry_beat():
    """Telemetry tick: flush the outbox and enqueue a beat when due (~6h±30m).

    Network failure is silent here by contract: rows stay queued in the
    outbox with backoff and the task returns normally.
    """
    from .entitlement import run_telemetry_beat

    return run_telemetry_beat()
