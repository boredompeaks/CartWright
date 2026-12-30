"""``?dry_run=true``: check a bulk write and show its result, writing nothing."""

from drf_spectacular.utils import OpenApiParameter
from rest_framework.exceptions import ValidationError

DRY_RUN_PARAMETER = OpenApiParameter(
    name="dry_run",
    type=bool,
    location=OpenApiParameter.QUERY,
    required=False,
    description="With `true`, validate and return current and resulting values "
    "without writing anything. Needs no `Idempotency-Key`.",
)


def supports_dry_run(view):
    """Mark ``view``; wrappers copy the mark, so it goes innermost."""
    view.supports_dry_run = True
    return view


def dry_run_requested(request):
    raw = request.query_params.get("dry_run")
    if raw is None:
        return False
    value = raw.lower()
    # Refused, never ignored: a misspelt dry run must not become a real write.
    if value not in ("true", "false"):
        raise ValidationError({"dry_run": ["must be true or false"]})
    return value == "true"


def is_dry_run(view, request):
    """False on a view that would ignore the flag and write anyway."""
    return getattr(view, "supports_dry_run", False) and dry_run_requested(request)
