"""Relax lock_timeout for tests about deadlock recovery, not lock timeouts.

The shipped 1 s/3 s caps are shorter than the waits these simulations
create; the current connection and every connection opened inside the
block wait uncapped.
"""

from contextlib import contextmanager

from django.db import connection
from django.db.backends.signals import connection_created


@contextmanager
def relaxed_lock_timeout():
    def _relax(sender, connection, **kwargs):
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = 0")

    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = 0")
    connection_created.connect(_relax, weak=False)
    try:
        yield
    finally:
        connection_created.disconnect(_relax)
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("RESET lock_timeout")
