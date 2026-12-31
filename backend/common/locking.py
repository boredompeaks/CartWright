"""The outermost row lock, shared by the money paths and keyed writes."""

from django.contrib.auth.models import User


def lock_user(user):
    """Lock ``user``'s row before any cart, order, product or shipping row.

    The lock is FOR NO KEY UPDATE, not FOR UPDATE: idempotency writers must
    still serialize with each other, but PostgreSQL's deferred FK checks take
    KEY SHARE on this row at COMMIT and KEY SHARE is compatible with NO KEY
    UPDATE. A plain FOR UPDATE would make a capture that holds a product wait
    for a checkout holding the user row (and the checkout waits for the
    product): the ABBA cycle D1 describes. FOR NO KEY UPDATE keeps the
    serialization without that conflict. Anonymous callers have no row and no
    actor FK, so this is a no-op for them.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return User.objects.select_for_update(no_key=True).get(pk=user.pk)
