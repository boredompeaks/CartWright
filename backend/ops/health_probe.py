"""The /health/ answer this process serves."""

from common import pressure
from common.probe_cache import ProbeCache

from .services import get_public_health


def _measure():
    return {**get_public_health(), "load": pressure.current()["state"]}


def _unconfirmed():
    checks = dict.fromkeys(
        (
            "database",
            "media_writable",
            "shipping_configured",
            "notification_outbox_healthy",
        ),
        False,
    )
    return {"status": "degraded", "checks": checks, "load": "ok"}


public_health = ProbeCache(_measure, _unconfirmed)
