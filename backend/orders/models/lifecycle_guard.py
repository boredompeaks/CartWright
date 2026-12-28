"""The state-machine checks ``Order.save`` runs before writing."""

import copy
from datetime import datetime
from typing import NamedTuple

from ..state import (
    CAPTURED_MONEY_PAYMENT_STATUSES,
    PAYMENT_CAPTURED,
    PAYMENT_METHOD_COD,
    fulfilment_transition_allowed,
    joint_guard_failures,
    payment_transition_allowed,
    precondition_failures,
    transition_allowed,
)


class StoredLifecycle(NamedTuple):
    status: str
    payment_status: str
    payment_method: str
    fulfilment_status: str
    held_for_refund_at: datetime | None


class Lifecycle(NamedTuple):
    status: str
    payment_status: str
    fulfilment_status: str


EDGE_CHECKS = (
    ("status", transition_allowed),
    ("payment_status", payment_transition_allowed),
    ("fulfilment_status", fulfilment_transition_allowed),
)


def check_lifecycle_write(order, update_fields):
    """Raise ``ValueError`` if saving ``order`` would make an illegal move.

    Edge guard (#66 slice): only a column this save actually writes is
    checked; create and self-transition pass. Preconditions run here too on a
    real status change (writers keep their own pre-checks).
    """
    written = _written_columns(update_fields)
    if not written:
        return
    row = (
        type(order)
        ._default_manager.filter(pk=order.pk)
        .values_list(*StoredLifecycle._fields)
        .first()
    )
    if row is None:
        return
    stored = StoredLifecycle(*row)
    before = Lifecycle(*(getattr(stored, name) for name in Lifecycle._fields))
    # The EFFECTIVE proposed tuple: a written column reads from memory, an
    # unwritten one from the stored row.
    proposed = Lifecycle(
        *(
            getattr(order if name in written else stored, name)
            for name in Lifecycle._fields
        )
    )
    _check_edges(order, stored, written)
    if proposed.status != before.status:
        _check_preconditions(order, stored, proposed, update_fields)
    # Joint guard on the effective tuple, and only when this save CHANGES it:
    # an unrelated edit of a legacy row already sitting in a forbidden combo
    # must keep saving (no new false rejections), while every move INTO one is
    # refused.
    if proposed != before:
        _check_joint(order, stored, before, proposed, update_fields)


def _written_columns(update_fields):
    """A full save strips payment_status, so it counts as written only when
    explicitly listed in update_fields; status and fulfilment_status are
    written by a full save, so an absent update_fields counts for them.
    """
    if update_fields is None:
        return {"status", "fulfilment_status"}
    return {name for name in Lifecycle._fields if name in update_fields}


def _check_edges(order, stored, written):
    for column, allowed in EDGE_CHECKS:
        if column not in written:
            continue
        old, new = getattr(stored, column), getattr(order, column)
        if column == "status" and _is_unpaid_cod_cancel(stored, new):
            continue
        if not allowed(old, new):
            _refuse_edge(order, column, old, new)


def _is_unpaid_cod_cancel(stored, new_status):
    """F3: a confirmed but still-unpaid COD order (cod_pending) cancels
    pre-dispatch; the status table alone cannot say so, and the refund seam
    refuses COD outright.
    """
    return (
        stored.status == "confirmed"
        and new_status == "cancelled"
        and stored.payment_status == "cod_pending"
        and stored.payment_method == PAYMENT_METHOD_COD
    )


def _refuse_edge(order, column, old, new):
    raise ValueError(f"Order #{order.pk} cannot move {column} from '{old}' to '{new}'.")


def _check_preconditions(order, stored, proposed, update_fields):
    """Run preconditions on a real status change, against the PROPOSED row.

    A capture that confirms in the same save is judged as confirmed, never as
    the held pending shape it is leaving. Writers pre-check and keep their own
    envelopes; this is the backstop for saves that bypass them.
    """
    candidate = copy.copy(order)
    candidate.status = proposed.status
    candidate.payment_status = proposed.payment_status
    candidate.fulfilment_status = proposed.fulfilment_status
    # payment_method is not lifecycle, but the COD branch of the shipped checks
    # reads it: trust memory only when the save writes it, else the stored row.
    if update_fields is None or "payment_method" in update_fields:
        candidate.payment_method = order.payment_method
    else:
        candidate.payment_method = stored.payment_method
    failures = precondition_failures(candidate, proposed.status)
    if failures:
        raise ValueError(
            f"Order #{order.pk} cannot move status to "
            f"'{proposed.status}': " + "; ".join(failures) + "."
        )


def _check_joint(order, stored, before, proposed, update_fields):
    failures = joint_guard_failures(
        *proposed,
        stored=tuple(before),
        held_for_refund=_records_late_held_capture(order, stored, update_fields),
    )
    if failures:
        raise ValueError(
            f"Order #{order.pk} cannot be "
            f"'{proposed.status}': " + "; ".join(failures) + "."
        )


def _records_late_held_capture(order, stored, update_fields):
    """The held-capture exemption is the bind's OWN save.

    It NEWLY sets the held marker while recording the capture (payment_status
    -> captured). A marker an earlier save left behind must never arm a later
    capture, even when re-listed in update_fields.
    """
    return (
        order.held_for_refund_at is not None
        and stored.held_for_refund_at is None
        and update_fields is not None
        and "payment_status" in update_fields
        and "held_for_refund_at" in update_fields
        and order.payment_status == PAYMENT_CAPTURED
        and stored.payment_status not in CAPTURED_MONEY_PAYMENT_STATUSES
    )
