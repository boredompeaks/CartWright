"""The refund status machine: every status write goes through here."""

from decimal import Decimal

from django.utils import timezone

from ..models import REFUND_ALLOWED_TRANSITIONS, Refund
from ..tax import refund_tax_portion


def _is_attested_exemption(target, expected_from, attestation):
    """The off-table edges a named attestation allows."""
    if attestation == "coalesce_restore":
        return (
            expected_from == Refund.Status.PROCESSED and target == Refund.Status.PENDING
        )
    if attestation == "force_settle":
        return target == Refund.Status.PROCESSED
    return (
        attestation in ("reconcile_verified_absent", "gateway_failed")
        and expected_from == Refund.Status.FAILED
        and target == Refund.Status.FAILED
    )


def _check_edge(target, expected_from, attestation, failure_code):
    """Raise ValueError unless the FSM allows this conditional update."""
    if (
        expected_from == Refund.Status.FAILED
        and target == Refund.Status.PENDING
        and attestation
        not in ("provider_refused_locked_retry", "expired_reopen_verified")
    ):
        raise ValueError(
            "Refund FAILED->PENDING requires provider_refused_locked_retry "
            "or expired_reopen_verified attestation."
        )
    if (
        target == Refund.Status.FAILED
        and failure_code == Refund.FailureCode.RESERVATION_EXPIRED
        and attestation != "sweep"
    ):
        raise ValueError(
            "Refund ->FAILED(reservation_expired) is the sweep caller's edge only."
        )
    allowed = REFUND_ALLOWED_TRANSITIONS.get(expected_from, set())
    if target in allowed or _is_attested_exemption(target, expected_from, attestation):
        return
    raise ValueError(
        f"Refund cannot move from '{expected_from}' to '{target}'. "
        f"Allowed from '{expected_from}': "
        f"{sorted(allowed)}."
    )


# (#167/#168/#183) FAILED->PENDING needs attestation
# "provider_refused_locked_retry" or "expired_reopen_verified";
# ->FAILED(reservation_expired) needs "sweep".
_REFUND_CREATE_STATUSES = {Refund.Status.PENDING, Refund.Status.PROCESSED}


def transition_refund(
    refund,
    target,
    *,
    expected_from,
    attestation=None,
    expected_claim_token=None,
    **fields,
):
    """Move ``refund`` to ``target`` by conditional update; return rowcount.

    ``expected_from=None`` creates the row. Entering PROCESSED freezes the tax
    portion, so the caller must hold the order lock for that edge.
    """
    if target == Refund.Status.PROCESSED and expected_from != target:
        fields["tax_amount"] = refund_tax_portion(refund.order, refund)
    elif target != Refund.Status.PROCESSED and expected_from == Refund.Status.PROCESSED:
        fields["tax_amount"] = Decimal("0.00")
    if expected_from is None:
        if target not in _REFUND_CREATE_STATUSES:
            raise ValueError(
                f"Refund cannot be created at '{target}'; "
                f"allowed: {sorted(_REFUND_CREATE_STATUSES)}."
            )
        for name, value in fields.items():
            setattr(refund, name, value)
        refund.status = target
        refund.save()
        return 1
    _check_edge(target, expected_from, attestation, fields.get("failure_code"))
    updates = dict(fields)
    updates["status"] = target
    updates.setdefault("updated_at", timezone.now())
    claim_qs = Refund.objects.filter(pk=refund.pk, status=expected_from)
    # task: PR193-delta2 -- settle/refuse gate.
    if expected_claim_token is not None:
        claim_qs = claim_qs.filter(claim_token=expected_claim_token)
    updated = claim_qs.update(**updates)
    if updated == 1:
        for name, value in updates.items():
            setattr(refund, name, value)
    return updated
