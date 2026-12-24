from django.apps import AppConfig


class CommonConfig(AppConfig):
    name = "common"

    def ready(self) -> None:
        # Single registration point (orders/apps precedent): importing
        # notifications registers the builtin handlers/channels, and
        # importing checks registers the common boot checks.
        from . import (
            checks,  # noqa: F401
            db_metrics,
            metrics_server,
            notifications,  # noqa: F401
        )

        db_metrics.connect()
        metrics_server.connect()
