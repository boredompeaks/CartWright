"""``?dry_run=true``: check a bulk write and show its result, writing nothing."""

from drf_spectacular.utils import OpenApiParameter
from rest_framework.exceptions import ValidationError

PARAMETER = "dry_run"
DRY_RUN_PARAMETER = OpenApiParameter(
    name=PARAMETER,
    type=bool,
    location=OpenApiParameter.QUERY,
    required=False,
    description="With `true`, validate and return current and resulting values "
    "without changing store data. Needs no `Idempotency-Key`. Send it once; any "
    "other query parameter is refused.",
)


def supports_dry_run(view):
    """Mark ``view``; wrappers copy the mark, so it goes innermost."""
    view.supports_dry_run = True
    return view


def _refuse(message):
    raise ValidationError({"error": f"{message}. Nothing was changed."})


def _means_dry_run(name):
    return name.strip().lower().replace("-", "").replace("_", "") == "dryrun"


def dry_run_requested(request):
    values = request.query_params.getlist(PARAMETER)
    if not values:
        return False
    if len(values) > 1:
        _refuse(f"Send {PARAMETER} only once")
    value = values[0].lower()
    if value not in ("true", "false"):
        _refuse(f"{PARAMETER} must be true or false")
    return value == "true"


def is_dry_run(view, request):
    """Whether this write is a preview.

    A request that may be asking for one in a way ``view`` would not honour is
    refused, never ignored: it must not become a real write.
    """
    names = request.query_params.keys()
    if not getattr(view, "supports_dry_run", False):
        body = request.data if isinstance(request.data, dict) else {}
        if any(_means_dry_run(name) for name in (*names, *body)):
            _refuse(f"{PARAMETER} is not supported here; remove it to make the change")
        return False
    unknown = sorted(set(names) - {PARAMETER})
    if unknown:
        _refuse(f"Unknown query parameter '{unknown[0]}'; only {PARAMETER} is accepted")
    return dry_run_requested(request)
