"""Curated merchant navigation over Django's permission-filtered admin app list."""

from django.urls import reverse

NAV_GROUPS = (
    (
        "orders",
        "Orders",
        (
            "orders.order",
            "orders.refundrequest",
            "orders.returnrequest",
            "orders.refund",
            "orders.coupon",
        ),
    ),
    (
        "products",
        "Products",
        ("products.product", "products.productvariant"),
    ),
    (
        "customers",
        "Customers",
        ("auth.user",),
    ),
    (
        "shipping",
        "Shipping",
        (
            "shipping.shipment",
            "shipping.shippingmethod",
            "shipping.shippingrate",
            "shipping.shippingprovider",
        ),
    ),
    (
        "settings",
        "Settings",
        (
            "ops.sitesettings",
            "ops.invoicesettings",
            "tax.taxpolicy",
            "tax.taxrate",
        ),
    ),
    (
        "advanced",
        "Advanced / System",
        (
            "accounts.totpdevice",
            "auth.group",
            "token_blacklist.blacklistedtoken",
            "token_blacklist.outstandingtoken",
            "orders.orderstatusevent",
            "orders.ordertaxline",
            "shipping.shipmentevent",
            "cart.cart",
        ),
    ),
)

_ADVANCED = "advanced"

_LISTED_KEYS = frozenset(key for _, _, keys in NAV_GROUPS for key in keys)


def _model_key(model_dict):
    model = model_dict["model"]
    return f"{model._meta.app_label}.{model._meta.model_name}"


def regroup_app_list(app_list) -> list:
    """Regroup Django's already permission-filtered app list into NAV_GROUPS order.

    Any visible model the curated groups do not name lands in Advanced so a new
    model can never leak into a merchant group.
    """
    present = {}
    order = []
    for app in app_list:
        for model_dict in app["models"]:
            key = _model_key(model_dict)
            if key not in present:
                present[key] = model_dict
                order.append(key)

    unlisted = [present[key] for key in order if key not in _LISTED_KEYS]
    index_url = reverse("admin:index")
    groups = []
    for slug, label, keys in NAV_GROUPS:
        models = [present[key] for key in keys if key in present]
        if slug == _ADVANCED:
            models.extend(unlisted)
        if not models:
            continue
        groups.append(
            {
                "name": label,
                "app_label": slug,
                "app_url": index_url,
                "has_module_perms": True,
                "models": models,
            }
        )
    return groups
