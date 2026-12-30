"""Published text for the cart operations."""

from config.api_docs import operation
from config.api_tags import STORE_CART
from products.api_docs import EXAMPLE_PRODUCT

_CART = {
    "id": 41,
    "items": [
        {
            "id": 88,
            "product": EXAMPLE_PRODUCT,
            "variant": 12,
            "quantity": 2,
            "created_at": "2026-01-15T10:30:00Z",
        }
    ],
    "coupon_code": None,
    "created_at": "2026-01-15T10:30:00Z",
    "updated_at": "2026-01-15T10:30:00Z",
}
_NO_LINE = "The cart or line is gone. Reload the cart."
_BAD_LINE = "Check quantity, stock and variant; `error` says which."

retrieve = operation(
    STORE_CART,
    "View the cart",
    "Returns the caller's cart, empty if there is none. Call it first as a "
    "guest, because it sets the cookies that later writes need.",
    returns=_CART,
)
add_item = operation(
    STORE_CART,
    "Add to cart",
    "Adds a product to the caller's cart, increasing the quantity if it is "
    "already there. Guests must send `X-CSRFToken`, the value of the "
    "`csrftoken` cookie.",
    sends={"product_id": 7, "variant_id": 12, "quantity": 2},
    returns=_CART,
    status=201,
    errors={400: _BAD_LINE, 404: "That product is not on sale."},
)
update_item = operation(
    STORE_CART,
    "Change a cart line",
    "Sets the quantity, and optionally the variant, of one line. `item_id` is "
    "the line's `id`, not the product id.",
    sends={"quantity": 3},
    returns=_CART,
    errors={400: _BAD_LINE, 404: _NO_LINE},
)
remove_item = operation(
    STORE_CART,
    "Remove a cart line",
    "Deletes one line and returns the updated cart, not an empty 204.",
    returns=_CART,
    errors={404: _NO_LINE},
)
apply_coupon = operation(
    STORE_CART,
    "Apply a coupon",
    "Attaches a coupon to the cart for any shopper. It is checked again at "
    "checkout, so it can still be refused there.",
    sends={"code": "EXAMPLE10"},
    returns={**_CART, "coupon_code": "EXAMPLE10"},
    errors={400: "The coupon cannot be used; show `error`.", 404: "No cart yet."},
)
remove_coupon = operation(
    STORE_CART,
    "Remove the coupon",
    "Detaches any coupon from the cart and returns the cart.",
    returns=_CART,
    errors={404: "No cart yet."},
)
