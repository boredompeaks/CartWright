"""Ending a user's existing sign-ins."""

from django.contrib.auth.models import AnonymousUser
from django.utils.functional import SimpleLazyObject
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from .models import FactorGeneration

GENERATION_SESSION_KEY = "mfa_generation"


def blacklist_user_refresh_tokens(user):
    """Blacklist all outstanding refresh tokens for user so pre-change sessions
    cannot mint access tokens. Caller runs this in the same transaction.
    """
    for outstanding in OutstandingToken.objects.filter(user=user):
        BlacklistedToken.objects.get_or_create(token=outstanding)


def end_user_sessions(user):
    """Refresh tokens and cookie sessions; access tokens run out on their own.

    Caller owns the transaction.
    """
    # Waits for an in-flight rotation, so its new token is in the next read.
    list(OutstandingToken.objects.select_for_update().filter(user=user))
    blacklist_user_refresh_tokens(user)
    FactorGeneration.bump(user)


def remember_generation(sender, request, user, **kwargs):
    """``user_logged_in``: the cookie session is good for this generation only."""
    if user.is_staff:
        seen = getattr(user, "signed_in_generation", None)
        request.session[GENERATION_SESSION_KEY] = (
            FactorGeneration.of(user) if seen is None else seen
        )


def factor_session_middleware(get_response):
    """Sign out a staff cookie session older than its user's authenticator."""

    def middleware(request):
        user = request.user
        # Lazy, so a request that never asks who is signed in costs nothing.
        request.user = SimpleLazyObject(lambda: _still_signed_in(request, user))
        return get_response(request)

    return middleware


def _still_signed_in(request, user):
    # Sessions from before this check carry no number and count as zero.
    if user.is_staff and (
        request.session.get(GENERATION_SESSION_KEY, 0) != FactorGeneration.of(user)
    ):
        request.session.flush()
        return AnonymousUser()
    return user
