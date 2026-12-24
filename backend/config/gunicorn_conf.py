"""Gunicorn hooks for multiprocess metrics.

Each worker writes under a reused slot number instead of its pid, so request
recycling continues the same files rather than adding new ones forever.
"""

import glob
import os

def on_starting(server):
    # Set in the master before any fork, so every worker inherits it.
    directory = os.environ.setdefault(
        "PROMETHEUS_MULTIPROC_DIR", "/tmp/cartwright-metrics"
    )
    os.makedirs(directory, exist_ok=True)
    for name in ("*.db", "pressure.json"):
        for path in glob.glob(os.path.join(directory, name)):
            os.remove(path)


def pre_fork(server, worker):
    taken = {getattr(other, "metrics_slot", None) for other in server.WORKERS.values()}
    worker.metrics_slot = next(n for n in range(len(taken) + 1) if n not in taken)


def post_fork(server, worker):
    from prometheus_client import values

    slot = worker.metrics_slot
    values.ValueClass = values.MultiProcessValue(lambda: slot)


def child_exit(server, worker):
    from prometheus_client import multiprocess

    multiprocess.mark_process_dead(worker.metrics_slot)
