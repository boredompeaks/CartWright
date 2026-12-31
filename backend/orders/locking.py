"""The canonical row-lock order for the money paths.

``docs/conventions.md`` ("Lock order") is the invariant; this module is where
a money writer asks for the outermost row. Deferred FK checks run at COMMIT
and take KEY SHARE on the referenced row, so a transaction that locks an order
or product before the user row can invert against a checkout that holds the
user row and waits for the product.
"""

from common.locking import lock_user

__all__ = ["lock_user"]
