"""The Celery worker's own /metrics listener, on the private network only.

The worker shares no filesystem with the web container, so it serves its values
itself; prefork children write to the same ``PROMETHEUS_MULTIPROC_DIR``.
"""

import logging
import threading
from wsgiref.simple_server import WSGIRequestHandler, make_server

from celery.signals import worker_process_shutdown, worker_ready
from django.conf import settings
from prometheus_client import CONTENT_TYPE_LATEST, multiprocess

from common import metrics
from common.metrics_http import METRICS_PATH, scrape_allowed

logger = logging.getLogger(__name__)


class _Quiet(WSGIRequestHandler):
    def log_message(self, format, *args):
        pass


def application(environ, start_response):
    if environ.get("PATH_INFO") != METRICS_PATH or not scrape_allowed(environ):
        start_response("404 Not Found", [("Content-Length", "0")])
        return [b""]
    body = metrics.render()
    start_response(
        "200 OK",
        [("Content-Type", CONTENT_TYPE_LATEST), ("Content-Length", str(len(body)))],
    )
    return [body]


def start_worker_exporter(**kwargs):
    """``worker_ready`` receiver. No token, no listener."""
    if not settings.METRICS_TOKEN:
        return None
    try:
        server = make_server(
            "0.0.0.0", settings.METRICS_WORKER_PORT, application, handler_class=_Quiet
        )
    except OSError:
        logger.warning("metrics_exporter_bind_failed", exc_info=True)
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def mark_child_dead(pid=None, **kwargs):
    """``worker_process_shutdown`` receiver: drop the child's live gauges."""
    if pid:
        multiprocess.mark_process_dead(pid)


def connect():
    worker_ready.connect(start_worker_exporter, dispatch_uid="cartwright_metrics")
    worker_process_shutdown.connect(mark_child_dead, dispatch_uid="cartwright_metrics")
