"""Published text for checkout, payment, order and refund operations."""

from config.api_docs import key_scope, operation
from config.api_tags import (
    ADMIN_ORDERS,
    STORE_CHECKOUT,
    STORE_ORDERS,
    WEBHOOKS,
)

_STAMP = "2026-01-15T10:30:00Z"
_ORDER = {
    "id": 501,
    "order_number": "ORD-2026-0A1B2C3D",
    "user": 12,
    "guest_email": "",
    "full_name": "Asha Example",
    "phone": "9000000000",
    "address": "12 Example Street",
    "city": "Bengaluru",
    "state": "Karnataka",
    "pincode": "560001",
    "status": "confirmed",
    "payment_status": "captured",
    "fulfilment_status": "unfulfilled",
    "payment_method": "prepaid",
    "coupon": "EXAMPLE10",
    "discount_amount": "299.80",
    "total_amount": "2698.20",
    "shipping_method": "standard",
    "shipping_amount": "0.00",
    "tax_amount": "0.00",
    "tax_inclusive": True,
    "shipping_method_code": "standard",
    "currency": "INR",
    "items": [
        {
            "id": 900,
            "product": 7,
            "product_name": "Sample Eau de Parfum",
            "sku": "SAMPLE-EDP-50",
            "variant_name": "50 ml",
            "price": "1499.00",
            "quantity": 2,
            "subtotal": "2998.00",
            "tax_amount": "0.00",
            "currency": "INR",
        }
    ],
    "created_at": _STAMP,
    "updated_at": _STAMP,
    "paid_at": _STAMP,
    "fulfilled_at": None,
    "shipped_at": None,
    "delivered_at": None,
    "cancelled_at": None,
    "refunded_at": None,
}
_GUEST_ORDER = {**_ORDER, "user": None, "guest_email": "asha@example.com"}
_PLACED_GUEST_ORDER = {
    **_GUEST_ORDER,
    "status": "pending",
    "payment_status": "pending",
    "paid_at": None,
    "guest_token": "example-guest-token",
}
_PAGE = {
    "count": 1,
    "total_pages": 1,
    "current_page": 1,
    "next_page": False,
    "previous_page": False,
}
_ORDER_PAGE = {**_PAGE, "results": [_ORDER]}

TO_STATUS_HELP = (
    "The status this call should move the order to. Refused (409) unless it is "
    "the order's next step. Required with an API key."
)

_SIGN_IN = "Send a valid access token."
_STAFF_SIGN_IN = "Send a staff token or API key."
_NO_PERMISSION = "Your role or key scope does not allow this; see `error`."
_NO_ORDER = "No such order for this caller. Check the id and credentials."
_BAD_GUEST_TOKEN = "No order matches. Use guest recovery to get a new token."
_MAINTENANCE = "The store is in maintenance. Retry later."

apply_coupon = operation(
    STORE_CHECKOUT,
    "Preview a coupon",
    "Shows what the current cart would cost with a coupon. It does not apply "
    "it; use the cart coupon endpoint for that.",
    sends={"code": "EXAMPLE10"},
    returns={
        "coupon": "EXAMPLE10",
        "subtotal": "2998.00",
        "discount": "299.80",
        "final_total": "2698.20",
    },
    errors={400: "The coupon cannot be used; show `error`.", 404: "No cart yet."},
)
checkout = operation(
    STORE_CHECKOUT,
    "Place an order",
    "Turns the caller's cart into an order, signed in or as a guest with "
    "`guest_email`. Save `guest_token` from the 201: retries with the same "
    "Idempotency-Key return the order without it.",
    sends={
        "full_name": "Asha Example",
        "phone": "9000000000",
        "address": "12 Example Street",
        "city": "Bengaluru",
        "state": "Karnataka",
        "pincode": "560001",
        "guest_email": "asha@example.com",
        "shipping_method": "standard",
        "payment_method": "prepaid",
        "coupon_code": "EXAMPLE10",
        "expected_total": "2698.20",
    },
    returns=_PLACED_GUEST_ORDER,
    status=201,
    errors={
        400: "Fix the input or cart; `error` says what is wrong.",
        404: "No cart to check out.",
        409: "Reload the cart and confirm again. For `idempotency_key_reused`, "
        "resend the original body with the same key to get the first answer. Use a "
        "new key only for a different order, after checking the first was not placed.",
        503: _MAINTENANCE,
    },
)
create_payment = operation(
    STORE_CHECKOUT,
    "Start a payment",
    "Creates the gateway payment for a pending order, for its owner or guest "
    "token holder. Open Razorpay Checkout with `key_id` and `razorpay_order_id` "
    "to get the signature for verification. `amount` is in minor units, such as "
    "paise.",
    sends={"order_id": 501},
    returns={
        "order_id": 501,
        "razorpay_order_id": "order_EXAMPLE123",
        "amount": 269820,
        "amount_in_rupees": "2698.20",
        "currency": "INR",
        "key_id": "rzp_test_example",
    },
    errors={
        400: "This order cannot be paid online; see `error`.",
        404: _NO_ORDER,
        409: "Retry if the payment is still being created; else see `error`.",
        503: "Payments are unavailable. Retry later.",
    },
)
verify_payment = operation(
    STORE_CHECKOUT,
    "Confirm a payment",
    "Checks the gateway's signature and confirms the order. A 400 saying it "
    "was already processed can mean payment succeeded, so reload the order.",
    sends={
        "order_id": 501,
        "razorpay_order_id": "order_EXAMPLE123",
        "razorpay_payment_id": "pay_EXAMPLE123",
        "razorpay_signature": "example-signature",
    },
    returns={
        "message": "Payment verified successfully",
        "order_id": 501,
        "razorpay_payment_id": "pay_EXAMPLE123",
        "status": "confirmed",
    },
    errors={
        400: "Verification failed or already processed. Reload the order.",
        404: _NO_ORDER,
        409: "Stock or coupon ran out after payment. Do not pay again.",
        503: "Payments are unavailable. Retry later.",
    },
)
order_list = operation(
    STORE_ORDERS,
    "List my orders",
    "Returns the signed-in shopper's orders, newest first. A page past the end "
    "returns the last page, not 404.",
    returns=_ORDER_PAGE,
    errors={401: _SIGN_IN},
)
order_detail = operation(
    STORE_ORDERS,
    "Get my order",
    "Returns one order belonging to the signed-in shopper. Someone else's "
    "order answers 404.",
    returns=_ORDER,
    errors={401: _SIGN_IN, 404: _NO_ORDER},
)
invoice = operation(
    STORE_ORDERS,
    "Download the invoice",
    "Returns the invoice PDF to the order's owner or guest token holder. It is "
    "not available until the order qualifies.",
    errors={404: _NO_ORDER, 409: "No invoice yet; `error` says why."},
)
credit_note = operation(
    STORE_ORDERS,
    "Download credit notes",
    "Returns the credit note PDF to the order's owner or guest token holder. "
    "One exists only after a refund.",
    errors={404: _NO_ORDER, 409: "No credit note yet; `error` says why."},
)
guest_order = operation(
    STORE_ORDERS,
    "Get a guest order",
    "Returns a guest's order using the `X-Guest-Order-Token` header. The token "
    "is the credential; an order number alone is never enough.",
    returns=_GUEST_ORDER,
    errors={404: _BAD_GUEST_TOKEN},
)
guest_recovery = operation(
    STORE_ORDERS,
    "Recover a guest order",
    "Emails a one-time claim code for a guest order; anyone may call it. It "
    "always answers 200, whether or not the details match.",
    sends={"email": "asha@example.com", "order_number": "ORD-2026-0A1B2C3D"},
)
guest_claim = operation(
    STORE_ORDERS,
    "Claim a guest order",
    "Exchanges an emailed code for a new guest token. The old token stops "
    "working and the new one is shown only once.",
    sends={"order_number": "ORD-2026-0A1B2C3D", "code": "example-claim-code"},
    returns={**_GUEST_ORDER, "guest_token": "example-new-guest-token"},
    errors={400: "The code is wrong, used or expired. Request a new one."},
)
guest_claim_account = operation(
    STORE_ORDERS,
    "Move a guest order to my account",
    "Attaches a guest order to the signed-in shopper, using its guest token. "
    "The token stops working afterwards.",
    returns=_ORDER,
    errors={401: _SIGN_IN, 404: _BAD_GUEST_TOKEN},
)
list_returns = operation(
    STORE_ORDERS,
    "List my returns",
    "Returns the signed-in shopper's return requests, newest first.",
    errors={401: _SIGN_IN},
)
create_return = operation(
    STORE_ORDERS,
    "Request a return",
    "Asks to send items back from the signed-in shopper's order, identified by "
    "order number. It moves no money; staff review it first.",
    sends={
        "order_number": "ORD-2026-0A1B2C3D",
        "reason_code": "damaged",
        "reason_note": "The bottle arrived cracked.",
        "lines": [{"order_item": 900, "quantity_returned": 1}],
    },
    errors={
        400: "Fix the request body; see `error`.",
        401: _SIGN_IN,
        404: "No such order for this shopper. Check `order_number`.",
        409: "This order cannot be returned now; see `error`.",
    },
)
return_detail = operation(
    STORE_ORDERS,
    "Get a return",
    "Returns one of the signed-in shopper's return requests.",
    errors={401: _SIGN_IN, 404: "No such return for this shopper."},
)
refund_request = operation(
    STORE_ORDERS,
    "Request a refund",
    "Asks for a refund on the signed-in shopper's paid order. No money moves "
    "until staff act, and only one request can be open.",
    sends={"reason": "Arrived later than promised.", "items": [900]},
    errors={
        400: "Fix the request body; see `details`.",
        401: _SIGN_IN,
        404: _NO_ORDER,
        409: "Nothing paid to refund, or a request is already open.",
    },
)
admin_order_list = operation(
    ADMIN_ORDERS,
    "List all orders",
    "Returns every customer's orders, newest first, narrowed by every filter "
    "you send. An unknown or impossible filter is refused, never ignored. "
    + key_scope("orders.read"),
    returns=_ORDER_PAGE,
    errors={
        400: "A filter or query name is invalid; see `details`. In a URL, write "
        "the `+` of a time offset as `%2B`.",
        401: _STAFF_SIGN_IN,
        403: _NO_PERMISSION,
    },
)
admin_order_detail = operation(
    ADMIN_ORDERS,
    "Get any order",
    "Returns any customer's order, including their contact details. "
    + key_scope("orders.read"),
    returns=_ORDER,
    errors={401: _STAFF_SIGN_IN, 403: _NO_PERMISSION, 404: "No such order."},
)
admin_fulfil = operation(
    ADMIN_ORDERS,
    "Advance an order's fulfilment",
    "Moves an order one step: confirmed, shipped, delivered. Name the step in "
    "`to_status` so a repeat is refused instead of advancing again; API keys "
    "must send it and an Idempotency-Key. Delivering a cash-on-delivery order "
    "records its cash as received and takes the stock. " + key_scope("orders.fulfill"),
    sends={"to_status": "shipped"},
    returns={
        "message": "Order status advanced to shipped",
        "order_id": 501,
        "status": "shipped",
    },
    errors={
        400: "Check `to_status` and the Idempotency-Key; API keys need both. "
        "There is no `dry_run` here.",
        401: _STAFF_SIGN_IN,
        403: _NO_PERMISSION,
        404: "No such order, or it is outside your fulfilment queue.",
        409: "Not the next step, not ready to advance, or the Idempotency-Key "
        "was used for another request; see `error`.",
    },
)
admin_cancel = operation(
    ADMIN_ORDERS,
    "Cancel an order",
    "Cancels an unpaid order and releases its stock; paid orders must be "
    "refunded instead. Cancelling twice is harmless, and API keys must send an "
    "Idempotency-Key. " + key_scope("orders.cancel"),
    returns={"message": "Order cancelled", "order_id": 501, "status": "cancelled"},
    errors={
        400: "Send a valid Idempotency-Key (required with an API key) and no "
        "`dry_run`.",
        401: _STAFF_SIGN_IN,
        403: _NO_PERMISSION,
        404: "No such order.",
        409: "Money is held, the order has moved on, or the Idempotency-Key was "
        "used for another request; see `error`.",
    },
)
admin_refund = operation(
    ADMIN_ORDERS,
    "Refund an order",
    "Refunds a paid order, for finance and admin roles; only signed-in staff "
    "may omit `amount` to refund the whole balance. 202 means the gateway has "
    "not confirmed the refund: its amount is reserved and it settles by itself. "
    "To retry, send the same Idempotency-Key, amount and reason. "
    + key_scope("refunds.create"),
    sends={"amount": "250.00", "reason": "Damaged item"},
    returns={
        "message": "Refund issued",
        "order_id": 501,
        "status": "confirmed",
        "payment_status": "partially_refunded",
        "refunded_total": "250.00",
        "refundable_remaining": "2448.20",
        "refund": {
            "id": 77,
            "amount": "250.00",
            "kind": "partial",
            "status": "processed",
            "reason": "Damaged item",
            "gateway_refund_id": "rfnd_EXAMPLE123",
            "actor_id": 3,
            "created_at": _STAMP,
        },
    },
    status=201,
    errors={
        400: "Check the Idempotency-Key, reason and amount; see `error`. Cash on "
        "delivery cannot be refunded, and an API key must name an amount within "
        "its per-refund limit.",
        401: _STAFF_SIGN_IN,
        403: _NO_PERMISSION,
        404: "No such order.",
        409: "Refused, over an API key's 24-hour limit, in progress or "
        "unresolved; see `error`. Do not switch to a new Idempotency-Key while "
        "a refund may be pending; other refunds on the order can be refused "
        "until it is resolved.",
        502: "Outcome unknown. Resend the same request. It can answer 409 "
        '"already in progress" for up to about 15 minutes, so keep resending a '
        "few minutes apart, with the same Idempotency-Key.",
    },
)
razorpay_webhook = operation(
    WEBHOOKS,
    "Receive Razorpay events",
    "Razorpay calls this with a signed payment event, and gets 200 for recorded "
    "deliveries, even ones not applied. A recent capture whose order is not yet "
    "known gets 503, so it is sent again.",
    sends={
        "entity": "event",
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_EXAMPLE123",
                    "order_id": "order_EXAMPLE123",
                    "amount": 269820,
                    "currency": "INR",
                }
            }
        },
    },
    errors={
        400: "Bad signature or malformed event; nothing was applied.",
        503: "Not ready. Resend later.",
    },
)
