"""What every admin status writer shares."""

from ...models import OrderStatusEvent


def _append_status_event(order, *, from_status, to_status, actor, trigger):
    """One immutable audit row per transition.

    Callers MUST run this inside the transaction that persists the transition,
    so the two commit and roll back together."""
    return OrderStatusEvent.objects.create(
        order=order,
        from_status=from_status,
        to_status=to_status,
        actor=actor,
        trigger=trigger,
    )


class LockedOrdersMixin:
    """The bulk writers' row locks."""

    @staticmethod
    def _locked_orders(queryset, pks):
        """The bulk writers' locked read of the snapshot pks.

        The joins are stripped with ``select_related(None)`` because the
        changelist's select_related adds a join for every FK in
        ``list_display``, and ``user``/``coupon`` are nullable, so those are
        LEFT OUTER JOINs: PostgreSQL rejects FOR UPDATE over the nullable side
        of an outer join and SQLite silently drops it. Stripping costs no query
        (the loop reads Order columns, ``order.items`` and scalar preconditions
        only).
        """
        return (
            queryset.filter(pk__in=pks)
            .select_related(None)
            .select_for_update()
            .order_by("pk")
        )
