"""Staff role definitions and the single capability map for RBAC.

It is the one source of truth for roles and capabilities; Django Groups are synced
from ``STAFF_ROLES``.
"""

from django.contrib.auth.models import Group

ROLE_SUPPORT = "support"
ROLE_CATALOGUE = "catalogue"
ROLE_INVENTORY = "inventory"
ROLE_MARKETING = "marketing"
ROLE_FINANCE = "finance"
ROLE_ADMIN = "admin"
ROLE_SUPERADMIN = "superadmin"

# The seven staff roles in tier order: six operational roles, then the two
# privilege tiers.
STAFF_ROLES = (
    ROLE_SUPPORT,
    ROLE_CATALOGUE,
    ROLE_INVENTORY,
    ROLE_MARKETING,
    ROLE_FINANCE,
    ROLE_ADMIN,
    ROLE_SUPERADMIN,
)

# capability -> roles granted it. Least privilege by default: only the two
# privilege tiers hold the staff/settings capabilities.
CAPABILITY_ROLES = {
    "products.read": frozenset(
        {ROLE_SUPPORT, ROLE_CATALOGUE, ROLE_INVENTORY, ROLE_MARKETING, ROLE_ADMIN}
    ),
    "products.write": frozenset({ROLE_CATALOGUE, ROLE_ADMIN}),
    "products.publish": frozenset({ROLE_CATALOGUE, ROLE_ADMIN}),
    "inventory.read": frozenset({ROLE_INVENTORY, ROLE_CATALOGUE, ROLE_ADMIN}),
    "inventory.adjust": frozenset({ROLE_INVENTORY, ROLE_ADMIN}),
    "orders.read": frozenset({ROLE_SUPPORT, ROLE_FINANCE, ROLE_ADMIN}),
    # Spec 1.1 puts packing/shipping on the inventory operator, so fulfilment is
    # shared with support; order visibility, cancellation and refunds stay with
    # the roles named for them.
    "orders.fulfill": frozenset({ROLE_SUPPORT, ROLE_INVENTORY, ROLE_ADMIN}),
    "orders.cancel": frozenset({ROLE_SUPPORT, ROLE_ADMIN}),
    # A rate is money every future order will be charged, so it follows
    # finance/admin rather than the packing operator: working a shipment and
    # setting its price are different powers.
    "shipping.manage": frozenset({ROLE_FINANCE, ROLE_ADMIN}),
    # Working a shipment and its tracking trail is support/admin work; the
    # inventory operator is deliberately excluded because B03 pinned its set.
    # Read/write are split so a read-only role can take the trail without the pen.
    "shipments.read": frozenset({ROLE_SUPPORT, ROLE_ADMIN}),
    "shipments.write": frozenset({ROLE_SUPPORT, ROLE_ADMIN}),
    # Return review is support/admin work, split read/write because a return row
    # reaches a customer's order and address. Deliberately NOT granted to the
    # inventory operator: B03 pinned that role's capability set, and widening it
    # would undo a shipped contract.
    "returns.read": frozenset({ROLE_SUPPORT, ROLE_ADMIN}),
    "returns.write": frozenset({ROLE_SUPPORT, ROLE_ADMIN}),
    "refunds.create": frozenset({ROLE_FINANCE, ROLE_ADMIN}),
    "customers.read": frozenset({ROLE_SUPPORT, ROLE_FINANCE, ROLE_ADMIN}),
    "discounts.write": frozenset({ROLE_MARKETING, ROLE_ADMIN}),
    "reports.read": frozenset({ROLE_FINANCE, ROLE_MARKETING, ROLE_ADMIN}),
    # Access (role/staff management) and settings: admin holds both, and the
    # superadmin tier holds them plus platform configuration.
    "staff.manage": frozenset({ROLE_ADMIN, ROLE_SUPERADMIN}),
    "settings.manage": frozenset({ROLE_ADMIN, ROLE_SUPERADMIN}),
    # Granted only to the top tier, which stops an Admin from granting the tier
    # above itself (see ROLE_GRANT_CAPABILITY).
    "platform.configure": frozenset({ROLE_SUPERADMIN}),
}

# PRISTINE-13a (#52): capabilities that move money, reach customer PII or
# change stock, so a password alone must not be enough to exercise them. A
# capability set, not a role list, is what keeps the MFA population derived:
# granting one of these to another role widens MFA coverage with no second
# list to keep in step. Catalogue's and marketing's own write powers
# (``products.publish``, ``discounts.write``) stay single-factor -- step-up
# at the moment of publishing or discounting is a separate task -- but
# marketing is still in the population, because ``reports.read`` is already a
# capability that exposes the store's money.
MFA_REQUIRED_CAPABILITIES = frozenset(
    {
        "refunds.create",
        "shipping.manage",
        "reports.read",
        "customers.read",
        "orders.read",
        "inventory.adjust",
    }
)

# Roles whose own grant/revoke is a high-privilege access change, mapped to
# the capability that authorises it. Minting or unminting the top tier is
# spec 1.1 line 146 authority ("platform configuration"), so it needs a
# capability ``admin`` does not hold: an Admin manages staff roles through
# ``staff.manage`` but can never promote anyone — or itself — above its own
# tier. Django's ``is_superuser`` stays the bypass, as on every admin
# surface (see ``common.permissions.user_may_assign_role``).
ROLE_GRANT_CAPABILITY = {ROLE_SUPERADMIN: "platform.configure"}

# Entitlement feature bits (ops.entitlement is the authority; mirrored here
# as plain ints so this module stays importable without touching the DB).
# A cleared bit locks the matching non-core surface: exports/cohorts and
# >7-day date ranges (0x02), staff/permission management (0x04), and bulk
# mutations beyond one item per request (0x08). 0x10 is reserved.
FEATURE_EXPORTS = 0x02
FEATURE_STAFF_MANAGEMENT = 0x04
FEATURE_BULK = 0x08

# Capability -> feature bit a caller must hold to exercise it under the
# current entitlement. Capabilities absent here are core (0x01) and are
# never entitlement-gated: existing staff keep logging in and reading
# during a breach; only the surfaces below lock.
CAPABILITY_FEATURE_BITS = {
    "staff.manage": FEATURE_STAFF_MANAGEMENT,
    "platform.configure": FEATURE_STAFF_MANAGEMENT,
}


def sync_role_groups():
    """Create the staff role groups, keyed by role name; idempotent via
    ``get_or_create``."""
    return {role: Group.objects.get_or_create(name=role)[0] for role in STAFF_ROLES}
