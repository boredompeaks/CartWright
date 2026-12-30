"""Ending a user's existing sign-ins."""

from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.models import Session
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)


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
    # Sessions carry no user column; a reset is rare enough to read them all.
    live = Session.objects.filter(expire_date__gt=timezone.now())
    for session in live.iterator():
        if session.get_decoded().get(SESSION_KEY) == str(user.pk):
            session.delete()
