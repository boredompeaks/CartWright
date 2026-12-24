"""Count the database errors that mean the server is choking, by SQLSTATE."""

import sys

from celery.signals import task_failure, task_retry
from django.core.signals import got_request_exception
from django.db import DatabaseError, InterfaceError, OperationalError
from django.db.backends.signals import connection_created

from common import metrics
from common.db_timeouts import sqlstate_of

COUNTED_STATES = frozenset({"57014", "55P03", "40P01", "40001", "53300"})
# 57P01-03: the server is shutting down or not yet accepting.
_UNAVAILABLE_PREFIXES = ("08", "57P0")


def error_code(exc):
    """The metric code for ``exc``, or None for an error that is not load."""
    state = sqlstate_of(exc)
    if state in COUNTED_STATES:
        return state
    if state and state.startswith(_UNAVAILABLE_PREFIXES):
        return "connection"
    if state or not isinstance(exc, (OperationalError, InterfaceError)):
        return None
    # A refused connect carries no SQLSTATE, only the server's text.
    text = str(exc).lower()
    if "too many clients" in text or "remaining connection slots" in text:
        return "53300"
    return "connection" if "connection" in text else None


def count_db_error(exc):
    """Count ``exc`` once, however many layers report it."""
    if getattr(exc, "_cartwright_counted", False):
        return
    code = error_code(exc)
    if code:
        exc._cartwright_counted = True
        metrics.DB_ERRORS.labels(code, metrics.work_context.get()[0]).inc()


def _count_query_errors(execute, sql, params, many, context):
    try:
        return execute(sql, params, many, context)
    except DatabaseError as exc:
        count_db_error(exc)
        raise


def _wrap_connection(sender, connection, **kwargs):
    # Fires on every reconnect of the same wrapper object.
    if _count_query_errors not in connection.execute_wrappers:
        # First, not last: ``execute_wrapper()`` pops whatever is last.
        connection.execute_wrappers.insert(0, _count_query_errors)


def _count_unhandled(sender, **kwargs):
    # Connect and COMMIT failures never pass through a cursor wrapper.
    exc = sys.exc_info()[1]
    if exc is not None:
        count_db_error(exc)


def _count_task_error(sender=None, exception=None, reason=None, **kwargs):
    # The task boundary: a worker's connect and COMMIT failures surface here.
    exc = exception or reason
    if isinstance(exc, BaseException):
        count_db_error(exc)


def connect():
    for signal in (task_failure, task_retry):
        signal.connect(_count_task_error, dispatch_uid="cartwright_db_metrics")
    connection_created.connect(_wrap_connection, dispatch_uid="cartwright_db_metrics")
    got_request_exception.connect(
        _count_unhandled, dispatch_uid="cartwright_db_metrics"
    )
