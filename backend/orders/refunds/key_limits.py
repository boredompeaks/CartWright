"""The refund limits of a staff API key, enforced where money is reserved."""

from datetime import timedelta
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from accounts.models import ApiKey
from common.error_codes import ErrorCode

from ..models import Refund
from .errors import RefundKeyLimit, RefundRefused

WINDOW = timedelta(hours=24)


def lock_acting_key(request, amount):
    """The API key behind ``request``, locked; None for anyone else.

    Before the order lock, so two refunds by one key on different orders cannot
    both read the day's total before either has added to it.
    """
    acting = getattr(request.user, "acting_api_key", None)
    if acting is None:
        return None
    if amount is None:
        raise RefundRefused(
            "Name the amount: an API key cannot refund whatever is left",
            code="invalid",
        )
    key = ApiKey.objects.select_for_update(no_key=True).filter(pk=acting.pk).first()
    if key is None or key.revoked_at is not None:
        raise RefundRefused(
            "This API key was revoked: create a new one",
            code="conflict",
            cause=ErrorCode.API_KEY_REFUSED,
        )
    return key


def _spent(key, now, exclude_pk):
    """What the key's refunds took in the last 24 hours, or may have taken.

    A FAILED row counts until its outcome at the gateway is known. ``updated_at``
    only moves forward, so a row can count for longer than a day, never less.
    """
    rows = Refund.objects.filter(api_key=key, updated_at__gt=now - WINDOW).exclude(
        pk=exclude_pk
    )
    unknown = Q(
        status=Refund.Status.FAILED,
        failure_code__in=[
            Refund.FailureCode.RECONCILE_REQUIRED,
            Refund.FailureCode.SETTLE_OVERDRAWN,
        ],
        reconciled_absent_at__isnull=True,
    )
    held = Q(status__in=[Refund.Status.PENDING, Refund.Status.PROCESSED])
    return rows.filter(held | unknown).aggregate(total=Sum("amount"))[
        "total"
    ] or Decimal("0.00")


def refuse_over_key_limits(key, order, amount, *, reused_pk=None):
    """Hold a new attempt to the key's limits. The caller holds the key's lock.

    ``reused_pk`` is the row a retry reopens, whose money is this same money.
    """
    if key.refund_limit is None or key.refund_daily_limit is None:
        raise RefundKeyLimit(
            "This API key has no refund limits, so it cannot refund: create a new "
            "key with them"
        )
    currency = key.refund_currency
    if order.currency != currency:
        raise RefundKeyLimit(
            f"This API key's refund limits are in {currency}, not {order.currency}: "
            "issue this refund signed in",
            code="invalid",
        )
    if amount > key.refund_limit:
        raise RefundKeyLimit(
            f"Refund of {amount} is above this API key's limit of "
            f"{key.refund_limit} {currency} per refund: issue this refund signed in",
            code="invalid",
        )
    left = key.refund_daily_limit - _spent(key, timezone.now(), reused_pk)
    if amount > left:
        raise RefundKeyLimit(
            f"Refund of {amount} is above what this API key has left of its "
            f"{key.refund_daily_limit} {currency} for 24 hours: retry later or "
            "issue it signed in"
        )
