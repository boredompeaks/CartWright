"""Gunicorn hooks for multiprocess metrics.

Each worker writes under a reused slot number instead of its pid, so request
recycling continues the same files rather than adding new ones forever. No hook
may raise: a metrics fault must not stop the server.
"""

import glob
import os

from prometheus_client import multiprocess, values

from common import metrics_store

DIRECTORY_KEY = "PROMETHEUS_MULTIPROC_DIR"


def on_starting(server):
    # Set in the master before any fork, so every worker inherits it.
    directory = os.environ.setdefault(DIRECTORY_KEY, "/tmp/cartwright-metrics")
    if not metrics_store.prepare(directory):
        del os.environ[DIRECTORY_KEY]
        return
    for name in ("*.db", "pressure.json"):
        for path in glob.glob(os.path.join(directory, name)):
            try:
                os.remove(path)
            except OSError:
                server.log.warning("metrics_file_stuck path=%s", path, exc_info=True)


def when_ready(server):
    directory = os.environ.get(DIRECTORY_KEY)
    if directory:
        metrics_store.serve(directory)


def pre_fork(server, worker):
    taken = {getattr(other, "metrics_slot", None) for other in server.WORKERS.values()}
    worker.metrics_slot = next(n for n in range(len(taken) + 1) if n not in taken)


def post_fork(server, worker):
    directory = os.environ.get(DIRECTORY_KEY)
    if not directory:
        return
    slot = worker.metrics_slot
    metrics_store.discard_unreadable(directory, f"*_{slot}.db")
    values.ValueClass = metrics_store.safe_value_class(lambda: slot)


def child_exit(server, worker):
    try:
        multiprocess.mark_process_dead(worker.metrics_slot)
    except OSError:
        server.log.warning("metrics_slot_not_cleared", exc_info=True)
