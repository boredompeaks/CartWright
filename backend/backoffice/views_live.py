"""JSON poll endpoint for the admin live-refresh script."""

from django.http import JsonResponse
from django.views.decorators.http import require_GET

from .revision import get_revision


def _is_active_staff(user):
    return bool(user.is_authenticated and user.is_active and user.is_staff)


@require_GET
def revision(request):
    if not _is_active_staff(request.user):
        return JsonResponse({"error": "Forbidden"}, status=403)
    response = JsonResponse({"rev": get_revision()})
    # Poll responses must never be answered from a proxy cache.
    response["Cache-Control"] = "no-store"
    return response
