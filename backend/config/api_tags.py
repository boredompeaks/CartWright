"""Topic tags of the published API. Plain data, so settings can import it."""

STORE_ACCOUNT = "Store: Account"
STORE_CATALOGUE = "Store: Catalogue"
STORE_CART = "Store: Cart"
STORE_CHECKOUT = "Store: Checkout"
STORE_ORDERS = "Store: Orders"
ADMIN_SIGN_IN = "Admin: Sign-in"
ADMIN_ORDERS = "Admin: Orders"
ADMIN_CATALOGUE = "Admin: Catalogue"
ADMIN_OPERATIONS = "Admin: Operations"
WEBHOOKS = "Webhooks"

TAGS = [
    {"name": name, "description": description}
    for name, description in (
        (STORE_ACCOUNT, "Shopper registration, sign-in and account data."),
        (STORE_CATALOGUE, "Browsing products, wishlist and restock alerts."),
        (STORE_CART, "The shopper's basket, signed in or guest."),
        (STORE_CHECKOUT, "Delivery quotes, placing orders and taking payment."),
        (STORE_ORDERS, "A shopper's own orders, tracking, documents and returns."),
        (
            ADMIN_SIGN_IN,
            "Staff sign-in, two-factor setup and recovery, and API keys. A first "
            "device needs an enrollment token from an administrator; superusers "
            "enroll on the server.",
        ),
        (ADMIN_ORDERS, "Staff order handling and refunds."),
        (ADMIN_CATALOGUE, "Staff product, price and stock changes."),
        (ADMIN_OPERATIONS, "Service health and this document."),
        (WEBHOOKS, "Callbacks sent to us by the payment gateway and carriers."),
    )
]
