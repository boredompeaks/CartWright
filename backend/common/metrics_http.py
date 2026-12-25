"""Per-request counting. Scrapes never come through here (``metrics_store``)."""

import time

from common import metrics
from common.admission import classify_request
from common.db_timeouts import is_money_request


class MetricsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        # A paged series must exist at 0, or increase() misses its first event.
        for reason in ("no_thread", "pool_full", "queue_full", "wait_timeout"):
            metrics.SHED.labels("money", reason)
        # The other half of the shed share in MoneyRequestsShed.
        metrics.ADMITTED.labels("money")

    def __call__(self, request):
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
