"""Role-aware onboarding wizard steps, derived from real capabilities and data."""

from dataclasses import dataclass

from django.contrib.auth.models import User
from django.urls import reverse

from common.permissions import get_user_roles, user_has_capability
from common.roles import CAPABILITY_ROLES, ROLE_SUPERADMIN
from ops.models import SiteSettings
from orders.models import Order
from products.models import Product
from shipping.models import ShippingMethod

from .preferences import resolve_preferences


@dataclass(frozen=True)
class WizardStep:
    key: str
    title: str
    description: str
    capabilities: frozenset[str]
    href: str
    is_done: bool


@dataclass(frozen=True)
class _StepSpec:
    key: str
    title: str
    description: str
    capabilities: frozenset[str]
    url_name: str


_STEP_SPECS = (
    _StepSpec(
        key="store_identity",
        title="Set your store identity",
        description="Add your store name and logo so customers see your brand.",
        capabilities=frozenset({"settings.manage"}),
        url_name="admin:ops_sitesettings_changelist",
    ),
    _StepSpec(
        key="shipping",
        title="Set up shipping",
        description="Create at least one active shipping method and its rates.",
        capabilities=frozenset({"shipping.manage"}),
        url_name="admin:shipping_shippingmethod_changelist",
    ),
    _StepSpec(
        key="add_product",
        title="Add your first product",
        description="Create a product with a price and stock so it can be sold.",
        capabilities=frozenset({"products.write"}),
        url_name="admin:products_product_add",
    ),
    _StepSpec(
        key="review_orders",
        title="Review your orders",
        description="Open the order list to follow, fulfil and cancel orders.",
        capabilities=frozenset({"orders.read"}),
        url_name="admin:orders_order_changelist",
    ),
    _StepSpec(
        key="invite_team",
        title="Invite your team",
        description="Give each teammate a staff account and the role they need.",
        capabilities=frozenset({"staff.manage"}),
        url_name="admin:auth_user_changelist",
    ),
    _StepSpec(
        key="take_tour",
        title="Take the guided tour",
        description="See what each staff role can reach in the admin.",
        capabilities=frozenset(),
        url_name="admin-onboarding",
    ),
)

TAKE_TOUR_KEY = "take_tour"

SETUP_CAPABILITY = "settings.manage"


def _step_is_done(key: str, ui_state: dict) -> bool:
    if key == "store_identity":
        row = SiteSettings.objects.filter(pk=1).values_list("name", "logo").first()
        return bool(row and (row[0].strip() or row[1]))
    if key == "shipping":
        return ShippingMethod.objects.filter(is_active=True).exists()
    if key == "add_product":
        return Product.objects.exists()
    if key == "review_orders":
        return Order.objects.exists()
    if key == "invite_team":
        return User.objects.filter(is_staff=True, is_active=True).exists()
    if key == TAKE_TOUR_KEY:
        return key in (ui_state.get("completed") or [])
    return False


def is_setup_capable(user) -> bool:
    """Whether ``user`` may run the first-time store setup flow."""
    if not (user and user.is_authenticated and user.is_staff):
        return False
    return bool(user.is_superuser or user_has_capability(user, SETUP_CAPABILITY))


def _user_may_act(user, capabilities: frozenset[str]) -> bool:
    if not capabilities:
        return True
    if user.is_superuser:
        return True
    return any(user_has_capability(user, capability) for capability in capabilities)


def steps_for_user(user) -> list[WizardStep]:
    """Steps the user may act on, in tour order, with live completion flags."""
    prefs = resolve_preferences(user)
    steps = []
    for spec in _STEP_SPECS:
        if not _user_may_act(user, spec.capabilities):
            continue
        steps.append(
            WizardStep(
                key=spec.key,
                title=spec.title,
                description=spec.description,
                capabilities=spec.capabilities,
                href=reverse(spec.url_name),
                is_done=_step_is_done(spec.key, prefs.ui_state),
            )
        )
    return steps


def setup_steps_for_user(user) -> list[WizardStep]:
    """Store-setup steps only: the guided tour belongs to role onboarding."""
    return [step for step in steps_for_user(user) if step.key != TAKE_TOUR_KEY]


def role_context(user) -> dict:
    """The caller's roles plus the superuser-vs-superadmin distinction."""
    role_set = get_user_roles(user)
    roles = sorted(role_set)
    held = sorted(
        capability
        for capability, holders in CAPABILITY_ROLES.items()
        if user.is_superuser or role_set & holders
    )
    return {
        "roles": roles,
        "is_superuser": bool(user.is_superuser),
        "is_superadmin_role": ROLE_SUPERADMIN in roles,
        "held_capabilities": held,
    }
