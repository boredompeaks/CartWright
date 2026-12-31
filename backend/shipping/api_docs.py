"""Published text for delivery quotes, tracking and carrier callbacks."""

from config.api_docs import operation
from config.api_tags import STORE_CHECKOUT, STORE_ORDERS, WEBHOOKS

_SCAN = {"awb": "EXAMPLE123456", "current_status": "In Transit"}

estimate = operation(
    STORE_CHECKOUT,
    "Quote delivery",
    "Returns delivery options and prices for a state and pincode; anyone may "
    "call it. A place we cannot deliver to answers 400, not a zero price.",
    errors={400: "Send `state` and `pincode`, or we do not deliver there."},
)
tracking = operation(
    STORE_ORDERS,
    "Track an order",
    "Returns the parcels for an order to its owner or guest token holder. An "
    "order with nothing shipped yet also answers 404.",
    errors={
        404: "No parcels visible to this caller.",
        429: "Too many lookups. Wait for the `Retry-After` time.",
    },
)
shiprocket_webhook = operation(
    WEBHOOKS,
    "Receive Shiprocket updates",
    "Shiprocket calls this with tracking events, authenticated by its token "
    "header. Responses have no body: 403 bad token, 400 unreadable event, 404 "
    "unknown parcel or carrier not enabled.",
    sends=_SCAN,
)
delhivery_webhook = operation(
    WEBHOOKS,
    "Receive Delhivery updates",
    "Delhivery calls this with tracking events, authenticated by its token "
    "header. Responses have no body: 403 bad token, 400 unreadable event, 404 "
    "unknown parcel or carrier not enabled.",
    sends={"Shipment": {"AWB": "EXAMPLE123456", "Status": {"Status": "In Transit"}}},
)
