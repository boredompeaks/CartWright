"""What the admin says about a refund it has just acted on."""

from ..models import Refund


def refund_progress(refund):
    """What staff may truthfully be told a refund is."""
    if refund.status == Refund.Status.PROCESSED:
        return "issued"
    if refund.awaits_gateway:
        return "on its way (the gateway has not confirmed it yet)"
    return f"{refund.get_status_display().lower()}"
