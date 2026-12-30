"""Published text for the catalogue, stock and restock-alert operations."""

from config.api_docs import key_scope, operation
from config.api_tags import ADMIN_CATALOGUE, STORE_CATALOGUE

EXAMPLE_PRODUCT = {
    "id": 7,
    "name": "Sample Eau de Parfum",
    "slug": "sample-eau-de-parfum",
    "description": "An example product.",
    "price": "1499.00",
    "stock": 25,
    "category": "unisex",
    "image": None,
    "created_at": "2026-01-15T10:30:00Z",
    "in_stock": True,
    "variant_count": 1,
    "variants": [
        {
            "id": 12,
            "name": "50 ml",
            "image": None,
            "sku": "SAMPLE-EDP-50",
            "price": "1499.00",
            "stock": 25,
            "is_active": True,
            "position": 0,
            "size_value": "50.00",
            "size_unit": "ml",
            "weight_grams": 220,
        }
    ],
    "gallery": [],
}
_NEW_PRODUCT = {
    "name": "Sample Eau de Parfum",
    "description": "An example product.",
    "category": "unisex",
    "variants": [{"name": "50 ml", "price": "1499.00", "stock": 25}],
}
_ADJUSTMENT = {
    "product_id": 7,
    "variant_id": 12,
    "delta": 10,
    "reason": "restock",
    "note": "Example delivery",
}

PREVIEW_HELP = "Only with `dry_run`: nothing was written."

_SIGN_IN = "Send a staff token or API key."
_NO_PERMISSION = "Your role or key scope does not allow this; see `error`."
_NO_PRODUCT = "No such product."
_KEY_REUSED = "That Idempotency-Key was used for a different request."
_WRITE_ERRORS = {401: _SIGN_IN, 403: _NO_PERMISSION}

list_products = operation(
    STORE_CATALOGUE,
    "List products",
    "Searches and filters the catalogue, paginated; anyone may call it. "
    "`price` is the lowest active variant price.",
    returns={
        "count": 1,
        "total_pages": 1,
        "current_page": 1,
        "next_page": False,
        "previous_page": False,
        "results": [EXAMPLE_PRODUCT],
    },
    errors={400: "A filter value is invalid; see `error`."},
)
create_product = operation(
    ADMIN_CATALOGUE,
    "Create a product",
    "Adds a product with at least one variant. Send JSON, then add a photo with "
    "a multipart PATCH. " + key_scope("products.write"),
    sends=_NEW_PRODUCT,
    returns=EXAMPLE_PRODUCT,
    status=201,
    errors={
        400: "Fix the fields in `details`. Price and stock go on variants.",
        409: _KEY_REUSED,
        **_WRITE_ERRORS,
    },
)
retrieve_product = operation(
    STORE_CATALOGUE,
    "Get a product",
    "Returns one product by slug; anyone may call it. A product taken off sale "
    "answers 404.",
    returns=EXAMPLE_PRODUCT,
    errors={404: "No such product on sale."},
)
_UPDATE_ERRORS = {
    400: "Fix the fields in `details`. Price and stock go on variants.",
    404: _NO_PRODUCT,
    409: _KEY_REUSED,
    **_WRITE_ERRORS,
}
replace_product = operation(
    ADMIN_CATALOGUE,
    "Replace a product",
    "Overwrites a product, and `variants` replaces the whole set. Changing "
    "variant stock also needs `inventory.adjust`. " + key_scope("products.write"),
    sends=_NEW_PRODUCT,
    returns=EXAMPLE_PRODUCT,
    errors=_UPDATE_ERRORS,
)
update_product = operation(
    ADMIN_CATALOGUE,
    "Edit a product",
    "Changes only the fields you send, but `variants` replaces the whole set. "
    "Changing variant stock also needs `inventory.adjust`. "
    + key_scope("products.write"),
    sends={"description": "An updated example description."},
    returns={**EXAMPLE_PRODUCT, "description": "An updated example description."},
    errors=_UPDATE_ERRORS,
)
delete_product = operation(
    ADMIN_CATALOGUE,
    "Delete a product",
    "Permanently removes a product; sign in with product write access, as API "
    "keys cannot delete. Products with stock history cannot be deleted, so take "
    "them off sale instead.",
    errors={
        401: "Send a staff access token.",
        403: "Your role does not allow this, or you used an API key.",
        404: _NO_PRODUCT,
        409: "The product has stock history, or the Idempotency-Key was reused.",
    },
)
inventory_adjust = operation(
    ADMIN_CATALOGUE,
    "Adjust stock",
    "Adds or removes stock for one product or variant. `delta` is a change, not "
    "the new total. " + key_scope("inventory.adjust"),
    sends=_ADJUSTMENT,
    returns={
        "movement_id": 301,
        "product_id": 7,
        "delta": 10,
        "stock_after": 35,
        "reason": "restock",
        "note": "Example delivery",
    },
    status=201,
    errors={
        400: "Invalid field or Idempotency-Key, or stock would go below zero.",
        404: "No such product or variant.",
        409: _KEY_REUSED,
        **_WRITE_ERRORS,
    },
)
bulk_price = operation(
    ADMIN_CATALOGUE,
    "Set prices in bulk",
    "Updates many prices at once; one bad item rejects the whole batch. Each "
    "product needs exactly one active variant, and `dry_run=true` previews the "
    "result. " + key_scope("products.write"),
    sends={"items": [{"product_id": 7, "price": "1599.00"}]},
    returns={"updated": [{"product_id": 7, "price": "1599.00"}]},
    preview={
        "updated": [],
        "dry_run": True,
        "preview": [
            {
                "product_id": 7,
                "current_price": "1499.00",
                "resulting_price": "1599.00",
            }
        ],
    },
    errors={
        400: "Nothing was changed; `error` names the bad item.",
        409: _KEY_REUSED,
        **_WRITE_ERRORS,
    },
)
bulk_stock = operation(
    ADMIN_CATALOGUE,
    "Adjust stock in bulk",
    "Applies many stock changes at once; one bad item rejects the whole batch. "
    "Preview the result with `dry_run=true`. " + key_scope("inventory.adjust"),
    sends={"items": [_ADJUSTMENT]},
    returns={
        "adjusted": [
            {
                "product_id": 7,
                "variant_id": 12,
                "movement_id": 302,
                "delta": 10,
                "stock_after": 35,
                "reason": "restock",
                "note": "Example delivery",
            }
        ]
    },
    status=201,
    preview={
        "adjusted": [],
        "dry_run": True,
        "preview": [
            {
                "product_id": 7,
                "variant_id": 12,
                "delta": 10,
                "current_stock": 25,
                "resulting_stock": 35,
            }
        ],
    },
    errors={
        400: "Nothing was changed; `error` names the bad item.",
        409: _KEY_REUSED,
        **_WRITE_ERRORS,
    },
)
restock_subscribe = operation(
    STORE_CATALOGUE,
    "Ask for a restock alert",
    "Emails the shopper when a sold-out product returns. Guests send `email` "
    "and get 202 for any sold-out product on sale.",
    sends={"email": "asha@example.com"},
    errors={
        400: "The product is in stock already.",
        401: "Sign in, or send an `email`.",
        404: "No such product.",
    },
)
restock_cancel = operation(
    STORE_CATALOGUE,
    "Cancel a restock alert",
    "Turns off the signed-in shopper's alert for this product.",
    errors={401: "Sign in first.", 404: "No such product."},
)
unsubscribe_page = operation(
    STORE_CATALOGUE,
    "Show the unsubscribe page",
    "Serves the HTML page opened from a restock email. It changes nothing.",
)
unsubscribe = operation(
    STORE_CATALOGUE,
    "Unsubscribe from a restock alert",
    "Cancels one alert using the values from the email link. No sign-in is needed.",
    sends={"preference_id": 55, "token": "example-unsubscribe-token"},
    errors={404: "The link is not valid."},
)
