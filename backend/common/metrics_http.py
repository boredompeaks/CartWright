"""GET /metrics and per-request counting.

Answered here, above sessions, auth and admission, so it works during overload
and for a scraper that reaches the app by its internal name.
"""

import hmac
import time

from django.conf import settings
from django.http import HttpResponse
from prometheus_client import CONTENT_TYPE_LATEST

from common import metrics
from common.admission import classify_request
from common.db_timeouts import is_money_request

METRICS_PATH = "/metrics"
# Set by the public proxy chain; a private scraper sends none of them.
_PROXY_HEADERS = ("HTTP_X_FORWARDED_FOR", "HTTP_FORWARDED", "HTTP_CF_CONNECTING_IP")


def scrape_allowed(environ):
    """Bearer token on a direct connection; no configured token refuses all."""
    token = settings.METRICS_TOKEN
    if not token or any(header in environ for header in _PROXY_HEADERS):
        return False
    offered = environ.get("HTTP_AUTHORIZATION", "")
    return hmac.compare_digest(offered.encode(), f"Bearer {token}".encode())


class MetricsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        # A paged series must exist at 0, or increase() misses its first event.
        for reason in ("no_thread", "queue_full", "wait_timeout"):
            metrics.SHED.labels("money", reason)

    def __call__(self, request):
        if request.path == METRICS_PATH:
            if request.method != "GET" or not scrape_allowed(request.META):
                return HttpResponse(status=404)
            return HttpResponse(metrics.render(), content_type=CONTENT_TYPE_LATEST)
        cls = classify_request(
            request.path, request.method, request.META.get("QUERY_STRING", "")
        )
        money = cls == "money" or is_money_request(request.path, request.method)
        context = metrics.work_context.set((cls, money))
        started = time.monotonic()
        try:
            response = self.get_response(request)
        finally:
            metrics.work_context.reset(context)
        metrics.LATENCY.labels(cls).observe(time.monotonic() - started)
        metrics.REQUESTS.labels(cls, f"{response.status_code // 100}xx").inc()
        return response
