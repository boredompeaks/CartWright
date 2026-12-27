"""Plain-English descriptions for the staff roles and what they unlock.

The descriptions are prose only; the capability grants stay in
``common.roles.CAPABILITY_ROLES`` and the surfaces are derived from the
registered admin, so this module never becomes a second permission list.
"""

from common.onboarding import _capability_access, admin_surfaces
from common.roles import CAPABILITY_ROLES, STAFF_ROLES

ROLE_DESCRIPTIONS = {
    "support": (
        "Answers customers: reads orders and customers, helps with returns and "
        "shipments, and can fulfil or cancel orders."
    ),
    "catalogue": (
        "Maintains the product catalogue: adds, edits and publishes products, "
        "and reads stock levels."
    ),
    "inventory": (
        "Looks after stock and packing: adjusts inventory and fulfils orders."
    ),
    "marketing": "Runs promotions: manages discounts and reads reports.",
    "finance": (
        "Handles money: reads orders and customers, issues refunds, sets "
        "shipping rates and reviews reports."
    ),
    "admin": (
        "Runs the store day to day: manages staff, settings and every "
        "operational area, but cannot grant the superadmin tier."
    ),
    "superadmin": (
        "Manages staff access and high-privilege settings and can grant the "
        "superadmin tier; unlike a Django superuser, it reaches only what its "
        "capabilities cover."
    ),
}


def role_label(role):
    return role.replace("_", " ").capitalize()


def role_capabilities(role):
    """Capabilities ``role`` is granted, read from ``CAPABILITY_ROLES``."""
    return sorted(
        capability for capability, roles in CAPABILITY_ROLES.items() if role in roles
    )


def role_info(role, surfaces=None):
    """The label, description, capabilities and unlocked surfaces for ``role``."""
    if surfaces is None:
        surfaces = admin_surfaces()
    capabilities = [
        {
            "name": capability,
            "access": _capability_access(surfaces, capability),
        }
        for capability in role_capabilities(role)
    ]
    unlocked = []
    seen = set()
    for capability in capabilities:
        for access in capability["access"]:
            key = (access["url"], access["label"])
            if key not in seen:
                seen.add(key)
                unlocked.append(access)
    return {
        "name": role,
        "label": role_label(role),
        "description": ROLE_DESCRIPTIONS.get(role, ""),
        "capabilities": capabilities,
        "surfaces": unlocked,
    }


def all_role_infos(surfaces=None):
    """Every staff role's info, in the declared tier order."""
    if surfaces is None:
        surfaces = admin_surfaces()
    return [role_info(role, surfaces) for role in STAFF_ROLES]
