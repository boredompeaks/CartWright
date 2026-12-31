"""Published text for the operations endpoints."""

from config.api_docs import key_scope, operation
from config.api_tags import ADMIN_OPERATIONS

health_detail = operation(
    ADMIN_OPERATIONS,
    "Check service health",
    "Returns detailed health of the store's services. For uptime probes use the "
    "public `/health/` at the site root, outside `/api/v1/`. "
    + key_scope("reports.read"),
    errors={
        401: "Send a staff token or API key.",
        403: "Your role or key scope does not allow this; see `error`.",
    },
)
