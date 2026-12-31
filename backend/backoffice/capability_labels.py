"""Plain-English labels for staff capabilities, actions and admin surface kinds."""

CAPABILITY_LABELS = {
    "products.read": "View products",
    "products.write": "Edit products",
    "products.publish": "Publish or delist products",
    "inventory.read": "View stock",
    "inventory.adjust": "Adjust stock",
    "orders.read": "View orders",
    "orders.fulfill": "Fulfil orders",
    "orders.cancel": "Cancel orders",
    "shipping.manage": "Manage shipping rates and methods",
    "shipments.read": "View shipments",
    "shipments.write": "Work shipments",
    "returns.read": "View returns",
    "returns.write": "Review returns",
    "refunds.create": "Issue refunds",
    "customers.read": "View customers",
    "discounts.write": "Manage discounts",
    "reports.read": "View reports",
    "staff.manage": "Manage staff account access",
    "settings.manage": "Change store settings",
    "platform.configure": "Platform configuration",
}

KIND_LABELS = {
    "view": "View",
    "add": "Add",
    "change": "Edit",
    "delete": "Delete",
}

ACTION_LABELS = {
    "adjust_stock": "Adjust stock",
    "export_csv": "Export CSV",
    "delist_products": "Delist products",
    "relist_products": "Relist products",
    "mark_confirmed": "Confirm orders",
    "mark_shipped": "Mark as shipped",
    "mark_delivered": "Mark as delivered",
    "cancel_pending": "Cancel pending orders",
    "issue_refund": "Issue refunds",
}


def capability_label(capability_id):
    label = CAPABILITY_LABELS.get(capability_id)
    if label:
        return label
    cleaned = str(capability_id).replace(".", " ").replace("_", " ").strip()
    return cleaned.title() if cleaned else "Capability"


def action_label(action_id):
    label = ACTION_LABELS.get(action_id)
    if label:
        return label
    cleaned = str(action_id).replace("_", " ").strip()
    return cleaned.capitalize() if cleaned else "Bulk action"


def kind_label(kind_id):
    return KIND_LABELS.get(kind_id, str(kind_id).capitalize())
