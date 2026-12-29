"""Email verification, tracked separately from account status."""

from django.contrib.auth.models import User
from django.db import transaction

from accounts.models import PendingEmailVerification
from accounts.tokens import email_verification_token_generator
from common.models import AuditEvent


def awaiting_verification():
    """Accounts awaiting their first verification."""
    return User.objects.filter(
        is_active=False, pending_email_verification__isnull=False
    )


def activate_by_link(user_id, token):
    """Return whether the link leaves the account verified and active.

    State is read under the user row lock, never from the caller's copy.
    """
    with transaction.atomic():
        user = User.objects.select_for_update(no_key=True).filter(pk=user_id).first()
        if user is None or not email_verification_token_generator.check_token(
            user, token
        ):
            return False
        if user.is_active:
            return True
        if not PendingEmailVerification.objects.filter(user=user).exists():
            return False
        user.is_active = True
        user.save(update_fields=["is_active"])
        AuditEvent.record(
            AuditEvent.EventType.AUTH_EMAIL_VERIFIED,
            actor=user,
            detail={"username": user.username},
        )
    return True
