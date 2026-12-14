"""Back-in-stock handler, registered into the common registry (#241).

The handler re-reads the opt-in row at drain time: an opt-out landed
between enqueue and drain suppresses the mail, a delisted product raises
so the outbox retries (and dead-letters loudly) instead of mailing a 404
link, and the signed unsubscribe token is minted fresh per send attempt.
"""

from django.conf import settings
from django.core.signing import BadSignature, Signer

from common import notifications
from common.notifications import SendRequest, UnresolvableNotification

from .models import RestockNotification

BACK_IN_STOCK_EVENT = "product.back_in_stock"
UNSUBSCRIBE_SALT = "products.restock-unsubscribe.v1"


def unsubscribe_token(preference_id):
    return Signer(salt=UNSUBSCRIBE_SALT).sign(str(preference_id))


def preference_id_for_token(token):
    """The opt-in pk a signed token names, or None when it does not verify."""
    try:
        return int(Signer(salt=UNSUBSCRIBE_SALT).unsign(token))
    except (BadSignature, TypeError, ValueError):
        return None


def _resolve_preference(context):
    preference = context.get("preference")
    if preference is None:
        raise UnresolvableNotification(
            "product.back_in_stock context carries no preference"
        )
    if isinstance(preference, RestockNotification):
        return preference
    try:
        return RestockNotification.objects.get(pk=preference.get("pk"))
    except (AttributeError, RestockNotification.DoesNotExist, TypeError, ValueError):
        raise UnresolvableNotification(
            f"restock preference reference {preference!r} is gone"
        ) from None


def _notify_back_in_stock(context):
    """product.back_in_stock -> back-in-stock email to the opt-in owner."""
    preference = _resolve_preference(context)
    if not preference.active:
        return []
    product = preference.product
    if not product.is_active:
        raise RuntimeError(
            f"product {product.pk} is delisted; back-in-stock mail deferred"
        )
    # Owner-shaped address: accounts mail user.email; guests the stored one.
    recipient = (
        preference.email if preference.user_id is None else preference.user.email
    )
    base = getattr(settings, "UNSUBSCRIBE_BASE_URL", None) or settings.FRONTEND_URL
    unsubscribe_url = (
        f"{base}/api/products/restock-unsubscribe/"
        f"{preference.pk}/{unsubscribe_token(preference.pk)}/"
    )
    return [
        SendRequest(
            "email",
            recipient,
            "back_in_stock",
            f"Back in stock: {product.name}",
            {
                "product": product,
                "frontend_url": settings.FRONTEND_URL,
                "unsubscribe_url": unsubscribe_url,
            },
            preference.pk,
        )
    ]


def register():
    """Register the products-domain handlers (called from ProductConfig.ready)."""
    notifications.register_notification_handler(
        BACK_IN_STOCK_EVENT,
        _notify_back_in_stock,
        channels=("email",),
        category="catalogue",
        template="back_in_stock",
    )
