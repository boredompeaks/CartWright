"""The Celery worker's own /metrics listener.

The worker shares no filesystem with the web container, so it serves its values
itself; prefork children write to the same ``PROMETHEUS_MULTIPROC_DIR``.
"""

import logging
import os

from celery.signals import worker_process_shutdown, worker_ready
from prometheus_client import multiprocess

from common import metrics_store

logger = logging.getLogger(__name__)


def start_worker_exporter(**kwargs):
    """``worker_ready`` receiver."""
    directory = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    return metrics_store.serve(directory) if directory else None


def mark_child_dead(pid=None, **kwargs):
    """``worker_process_shutdown`` receiver: drop the child's live gauges."""
    if not pid:
        return
    try:
        multiprocess.mark_process_dead(pid)
    except OSError:
        logger.warning("metrics_child_not_cleared", exc_info=True)


def connect():
    worker_ready.connect(start_worker_exporter, dispatch_uid="cartwright_metrics")
    worker_process_shutdown.connect(mark_child_dead, dispatch_uid="cartwright_metrics")
