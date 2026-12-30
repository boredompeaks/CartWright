"""Shared DRF permission classes.

Authorization goes through ``permission_classes``, never inline ``is_staff`` checks;
``capability_required`` is the plain-Django twin for admin-chrome routes.
"""

from collections.abc import Callable, Iterable
from functools import wraps
from typing import TYPE_CHECKING

from django.contrib.auth.models import AnonymousUser, User
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.http import HttpRequest, HttpResponse
from django.urls import reverse
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.request import Request
from rest_framework.views import APIView

from common.roles import (
    CAPABILITY_ROLES,
    MFA_REQUIRED_CAPABILITIES,
    ROLE_GRANT_CAPABILITY,
    STAFF_ROLES,
)


class IsAdminUserOrReadOnly(BasePermission):
    """Read-only for everyone, staff-only for writes.

    Subclasses may pin ``write_capability`` to source writes from the roles map
    instead of the blanket ``is_staff`` flag.
    """

    # Keeps the 403 body byte-identical to the legacy inline gate.
    message = "Administrator access is required."
    write_capability: str | None = None

    def has_permission(self, request: Request, view: APIView) -> bool:
        if request.method in SAFE_METHODS:
            return True
        if self.write_capability is not None:
            if user_has_capability(request.user, self.write_capability):
                return True
        elif request.user and request.user.is_staff:
            return True
        # Raised rather than returning False: with a JWT authenticator DRF would
        # turn a failed check into 401 for guests; the pinned contract is 403.
        raise PermissionDenied(self.message)


_ROLE_SET = frozenset(STAFF_ROLES)


def get_user_roles(user: User | AnonymousUser | None) -> frozenset[str]:
    """Staff roles a user holds from Group membership, intersected with
    ``STAFF_ROLES`` so unrelated groups grant nothing."""
    if not (user and user.is_authenticated):
        return frozenset()
    return frozenset(user.groups.values_list("name", flat=True)) & _ROLE_SET


def user_has_capability(user: User | AnonymousUser | None, capability: str) -> bool:
    """True when one of the user's roles grants ``capability``; unknown
    identifiers deny by default.

    A user signed in with an API key also needs it among the key's scopes. The
    check is here so that no caller of this function can forget it.
    """
    return user_has_any_capability(user, frozenset({capability}))


def user_has_any_capability(
    user: User | AnonymousUser | None, capabilities: frozenset[str]
) -> bool:
    """:func:`user_has_capability` for any of several, reading the roles once."""
    key = getattr(user, "acting_api_key", None)
    if key is not None:
        capabilities &= key.capabilities
    if not capabilities:
        return False
    roles = get_user_roles(user)
    return any(roles & CAPABILITY_ROLES.get(name, frozenset()) for name in capabilities)


class CapabilityPermission(BasePermission):
    """Deny unless the user's staff role grants the pinned ``capability``.

    The unpinned base denies everyone. Denials raise so DRF answers 403, not 401,
    for guests (same reasoning as ``IsAdminUserOrReadOnly``).
    """

    if TYPE_CHECKING:
        # Subclasses pin this; the base is deliberately unpinned and denies.
        capability: str
    else:
        capability = None
    message = "You do not have permission to perform this action."

    def has_permission(self, request: Request, view: APIView) -> bool:
        if user_has_capability(request.user, self.capability):
            return True
        raise PermissionDenied(self.message)


def capability_required(
    capability: str,
) -> Callable[[Callable[..., HttpResponse]], Callable[..., HttpResponse]]:
    """Decorator: the plain-Django twin of ``CapabilityPermission``.

    Anonymous callers go to the admin login and an authenticated caller without
    the capability gets 403. Staff membership is required too, matching every
    other view inside ``/admin/``; the superuser bypass is preserved.
    """

    def decorator(
        view: Callable[..., HttpResponse],
    ) -> Callable[..., HttpResponse]:
        @wraps(view)
        def gated(
            request: HttpRequest, *args: object, **kwargs: object
        ) -> HttpResponse:
            user = request.user
            if not user.is_authenticated:
                return redirect_to_login(
                    request.get_full_path(), reverse("admin:login")
                )
            if user.is_superuser or (
                user.is_staff and user_has_capability(user, capability)
            ):
                return view(request, *args, **kwargs)
            raise DjangoPermissionDenied(
                "You do not have permission to perform this action."
            )

        return gated

    return decorator


def capability_required_any(
    capabilities: Iterable[str],
) -> Callable[[Callable[..., HttpResponse]], Callable[..., HttpResponse]]:
    """Decorator: like :func:`capability_required` but passes when the caller
    holds any one of ``capabilities``; each surface still gates its own results."""

    def decorator(
        view: Callable[..., HttpResponse],
    ) -> Callable[..., HttpResponse]:
        @wraps(view)
        def gated(
            request: HttpRequest, *args: object, **kwargs: object
        ) -> HttpResponse:
            user = request.user
            if not user.is_authenticated:
                return redirect_to_login(
                    request.get_full_path(), reverse("admin:login")
                )
            if user.is_superuser or (
                user.is_staff
                and any(
                    user_has_capability(user, capability) for capability in capabilities
                )
            ):
                return view(request, *args, **kwargs)
            raise DjangoPermissionDenied(
                "You do not have permission to perform this action."
            )

        return gated

    return decorator


def _permission_class_name(capability: str) -> str:
    """``orders.fulfill`` -> ``HasOrdersFulfill`` (stable, importable name)."""
    return "Has" + "".join(part.capitalize() for part in capability.split("."))


def capability_permission(capability: str) -> type[CapabilityPermission]:
    """Factory: a ``CapabilityPermission`` subclass pinned to one capability."""
    return type(
        _permission_class_name(capability),
        (CapabilityPermission,),
        {"capability": capability},
    )


def user_may_assign_role(user: User | AnonymousUser | None, role: str) -> bool:
    """Whether ``user`` may add or remove ``role`` on a staff account.

    The escalation guard, in two steps: roles in ``ROLE_GRANT_CAPABILITY`` need
    their own capability, so an Admin can never promote above its tier; and a
    caller may only move a role whose every capability it already holds
    (``CAPABILITY_ROLES``), so the superadmin tier cannot hand out operational
    authority it lacks. The superuser bypass is preserved.
    """
    if not (user and user.is_authenticated):
        return False
    if user.is_superuser:
        return True
    required = ROLE_GRANT_CAPABILITY.get(role)
    if required is not None and not user_has_capability(user, required):
        return False
    return all(
        user_has_capability(user, capability)
        for capability, roles in CAPABILITY_ROLES.items()
        if role in roles
    )


def capability_or_read_only(capability: str) -> type[IsAdminUserOrReadOnly]:
    """Factory: public reads, writes gated by the pinned capability, reusing
    ``IsAdminUserOrReadOnly``'s 403 body."""
    return type(
        _permission_class_name(capability) + "OrReadOnly",
        (IsAdminUserOrReadOnly,),
        {"write_capability": capability},
    )


# One named class per capability; a test pins the set to ``CAPABILITY_ROLES``.
HasProductsRead = capability_permission("products.read")
HasProductsWrite = capability_permission("products.write")
HasProductsPublish = capability_permission("products.publish")
HasInventoryRead = capability_permission("inventory.read")
HasInventoryAdjust = capability_permission("inventory.adjust")
HasOrdersRead = capability_permission("orders.read")
HasOrdersFulfill = capability_permission("orders.fulfill")
HasOrdersCancel = capability_permission("orders.cancel")
HasRefundsCreate = capability_permission("refunds.create")
# The shipping rate admin gate; required by the one-class-per-capability
# invariant even though the public estimate is read-only.
HasShippingManage = capability_permission("shipping.manage")
# Shipment tracking gates; no customer endpoint uses them, but the
# one-class-per-capability invariant requires them.
HasShipmentsRead = capability_permission("shipments.read")
HasShipmentsWrite = capability_permission("shipments.write")
# Return-request staff gates for the review queue; required by the
# one-class-per-capability invariant.
HasReturnsRead = capability_permission("returns.read")
HasReturnsWrite = capability_permission("returns.write")
HasCustomersRead = capability_permission("customers.read")
HasDiscountsWrite = capability_permission("discounts.write")
HasReportsRead = capability_permission("reports.read")
HasStaffManage = capability_permission("staff.manage")
HasSettingsManage = capability_permission("settings.manage")
# The one capability superadmin holds and admin does not; authorises granting
# that tier itself (see ``user_may_assign_role``).
HasPlatformConfigure = capability_permission("platform.configure")

# Public catalogue reads, writes gated by ``products.write``.
HasProductsWriteOrReadOnly = capability_or_read_only("products.write")


def is_privileged(user: User | AnonymousUser | None) -> bool:
    """The accounts mandatory-MFA population: ``staff.manage`` holders plus
    Django superusers, so the trust anchor cannot slip past the factor."""
    if not (user and user.is_authenticated):
        return False
    return user.is_superuser or user_has_capability(user, "staff.manage")


def may_view_audit(user: User | AnonymousUser | None) -> bool:
    """Who may read the audit ledger, wherever it is embedded."""
    if not (user and user.is_authenticated):
        return False
    return user.is_superuser or (
        user.is_staff and user_has_capability(user, "staff.manage")
    )


def requires_mfa(user: User | AnonymousUser | None) -> bool:
    """PRISTINE-13a (#52): the accounts mandatory MFA applies to.

    Widens :func:`is_privileged` from "manages staff access" to "holds any
    capability that moves money, reaches customer PII or changes stock" --
    ``MFA_REQUIRED_CAPABILITIES`` -- so the finance, support and inventory
    roles face the second factor too. Membership is resolved against
    ``CAPABILITY_ROLES`` for the user's groups: no role name appears here, so
    granting one of those capabilities to another role widens the population
    with no second list to keep in step.

    The ``is_privileged`` arm is kept in the union on purpose. It is the
    pre-existing rule (superuser, or ``staff.manage``) that this predicate may
    replace at the doors (PRISTINE-13b), and a widening must never narrow:
    the ``superadmin`` tier holds only privilege-management capabilities, so
    dropping the arm would silently exempt the highest tier.
    """
    if not (user and user.is_authenticated):
        return False
    # ``is_privileged``'s two arms, joined to the set so roles are read once.
    return user.is_superuser or user_has_any_capability(
        user, MFA_REQUIRED_CAPABILITIES | {"staff.manage"}
    )


def may_enroll_mfa(user: User | AnonymousUser | None) -> bool:
    """Who MAY set up a second factor; :func:`requires_mfa` is who MUST."""
    return requires_mfa(user) or bool(user and user.is_active and user.is_staff)


class IsPrivilegedRole(BasePermission):
    """Permission twin of :func:`is_privileged` for the MFA endpoints; the
    superuser bypass keeps enrollment from dead-locking the trust anchor."""

    message = "Multi-factor authentication management requires privileged staff access."

    def has_permission(self, request: Request, view: APIView) -> bool:
        if is_privileged(request.user):
            return True
        raise PermissionDenied(self.message)
