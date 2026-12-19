"""CSRF enforcement for session-cookie mutations.

DRF's stock ``SessionAuthentication`` skips anonymous requests, but the guest cart's
identity is the session itself; this gate covers it.
"""

from django.conf import settings
from rest_framework.authentication import SessionAuthentication
from rest_framework.request import Request

# The signed guest identity the cart GET issues (cart.services). Declared here
# with the other cookies the gate understands so common never imports cart.
GUEST_ID_COOKIE = "cart_guest"


class SessionCartCSRFAuthentication(SessionAuthentication):
    """CSRF gate for every request that rides the session cookie.

    Runs after JWTAuthentication, so bearer requests short-circuit the chain and
    never reach it. Returns ``None`` always: this is a pure gate, not an
    authentication source.
    """

    def authenticate(self, request: Request) -> None:
        user = getattr(request._request, "user", None)
        if user is not None and user.is_active:
            self.enforce_csrf(request)
            return None
        cookies = request._request.COOKIES
        if (
            settings.SESSION_COOKIE_NAME in cookies
            or settings.CSRF_COOKIE_NAME in cookies
            or GUEST_ID_COOKIE in cookies
        ):
            # Guest-cart extension: an anonymous request carrying the session,
            # the CSRF cookie or the guest identity the cart GET issued is held
            # to the same standard - the guest cookie alone resolves and
            # mutates that guest's cart. A fresh visitor has none, so there is
            # nothing to forge.
            self.enforce_csrf(request)
        return None
