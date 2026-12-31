"""Per-request staff preferences: timezone, language and theme on /admin/."""

from django.utils import timezone, translation

from .preferences import resolve_preferences

ADMIN_PREFIX = "/admin/"


class StaffPreferenceMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith(ADMIN_PREFIX):
            return self.get_response(request)

        user = request.user
        if not (user.is_authenticated and user.is_active and user.is_staff):
            return self.get_response(request)

        prefs = resolve_preferences(user)
        request.staff_preferences = prefs
        try:
            timezone.activate(prefs.timezone)
            translation.activate(prefs.language)
            return self.get_response(request)
        finally:
            # Thread locals must not leak into the next request on this thread.
            timezone.deactivate()
            translation.deactivate()
