"""The canonical row-lock order for the money paths.

``docs/conventions.md`` ("Lock order") is the invariant; this module is the
one place a writer asks for the outermost row. Deferred FK checks run at
COMMIT and take KEY SHARE on the referenced row, so a transaction that locks
an order or product before the user row can invert against a checkout that
holds the user row and waits for the product.
"""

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
