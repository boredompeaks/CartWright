"""Email verification, tracked separately from account status."""

from django.contrib.auth.models import User
from django.db import transaction

from accounts.tokens import email_verification_token_generator
from common.models import AuditEvent


def awaiting_verification():
    """Accounts that may still verify themselves; staff accounts never do."""
    return User.objects.filter(
        is_active=False,
        is_staff=False,
        is_superuser=False,
        groups__isnull=True,
        pending_email_verification__isnull=False,
    )


def activate_by_link(candidate, token):
    """Return whether the link leaves the account verified and active.

    A bad token takes no lock; state is then re-read under the user row lock.
    """
    if not email_verification_token_generator.check_token(candidate, token):
        return False
    with transaction.atomic():
        user = (
            User.objects.select_for_update(no_key=True).filter(pk=candidate.pk).first()
        )
        if user is None or not email_verification_token_generator.check_token(
            user, token
        ):
            return False
        if user.is_active:
            return True
        if not awaiting_verification().filter(pk=user.pk).exists():
            return False
        user.is_active = True
        user.save(update_fields=["is_active"])
        AuditEvent.record(
            AuditEvent.EventType.AUTH_EMAIL_VERIFIED,
            actor=user,
            detail={"username": user.username},
        )
    return True
