from django import forms
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.utils import unquote
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.contrib.auth.forms import UserChangeForm
from django.contrib.auth.models import Group, User
from django.core.exceptions import PermissionDenied
from django.db.models import Count, IntegerField, OuterRef, Subquery, Sum
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.views.decorators.debug import sensitive_variables

from backoffice.role_descriptions import (
    ROLE_DESCRIPTIONS,
    role_info,
    role_label,
)
from common.admin import CONFIRM_FIELD, CONFIRMATION_YES, RoleAwareModelAdmin
from common.audit import log_mutation
from common.models import AuditEvent
from common.permissions import (
    may_enroll_mfa,
    requires_mfa,
    user_has_capability,
    user_may_assign_role,
)
from common.roles import ROLE_SUPERADMIN, STAFF_ROLES
from orders.models import Order

from .mfa_enrollment import (
    Refused,
    issue_token,
    refusal_to_issue_token,
    refusal_to_manage,
    reset_mfa,
    send_token_email,
    storefront_enroll_url,
)

# The login form and throttle live in ``mfa_form`` so config.admin can import
# them without this models-bearing module; re-exported for existing callers.
from .mfa_form import (  # noqa: F401
    ADMIN_LOGIN_THROTTLE_MESSAGE,
    AdminLoginThrottle,
    MFAAdminAuthenticationForm,
)
from .models import FactorGeneration, MFAEnrollmentToken, TOTPDevice

admin.site.unregister(User)

# A staff-role change is a privilege grant, so it gets the same confirm
# interstitial as the destructive bulk actions; its wording says it can be undone.
ROLE_CHANGE_ACTION = "staff_role_change"
ROLE_CHANGE_WARNING = (
    "adds or removes staff authority on this account. Confirm to continue."
)
SELF_EDIT_MESSAGE = "You can't change your own roles or permissions. Ask another admin."

# Carries a new token across the redirect: signed, read once, never server-side.
MFA_TOKEN_COOKIE = "mfa_new_token"

# URL slug -> (why not, service, button label, what the confirmation page says).
MFA_ACTIONS = {
    "enrollment-token": (
        refusal_to_issue_token,
        issue_token,
        "Issue enrollment token",
        "Any earlier token for this account stops working, and they are signed out "
        "of older admin sessions.",
    ),
    "reset": (
        refusal_to_manage,
        reset_mfa,
        "Reset MFA",
        "Removes their device and recovery codes, revokes their API keys, ends "
        "their sign-ins and issues a new enrollment token. Access tokens already "
        "issued work until they expire.",
    ),
}


def _mfa_is_optional(user):
    return may_enroll_mfa(user) and not requires_mfa(user)


class RoleCardsWidget(forms.CheckboxSelectMultiple):
    """Render the role options as a collapsed card picker, posting the same Group pks.

    It keeps ``CheckboxSelectMultiple``'s multi-value handling, so POSTed
    ``staff_roles`` pks validate exactly as the previous multi-select did. The
    native ``details`` element needs no script and stays closed until opened.
    """

    def render(self, name, value, attrs=None, renderer=None):
        selected = {str(item) for item in (value or ())}
        cards = []
        selected_labels = []
        for option_value, option_label in self.choices:
            info = role_info(str(option_label))
            input_id = f"id_{name}_{option_value}"
            checked = str(option_value) in selected
            if checked:
                selected_labels.append(info["label"])
            surfaces = format_html_join(
                "",
                '<li><a href="{}">{}</a></li>',
                ((surface["url"], surface["label"]) for surface in info["surfaces"]),
            )
            surfaces_html = (
                format_html(
                    '<ul class="role-surfaces">{}</ul>',
                    surfaces,
                )
                if surfaces
                else ""
            )
            cards.append(
                format_html(
                    '<div class="role-card">'
                    '<label for="{}">'
                    '<input type="checkbox" name="{}" value="{}" id="{}"{}> '
                    "<strong>{}</strong>"
                    "</label>"
                    '<p class="role-description">{}</p>'
                    "{}"
                    "</div>",
                    input_id,
                    name,
                    option_value,
                    input_id,
                    mark_safe(" checked") if checked else "",
                    info["label"],
                    info["description"],
                    surfaces_html,
                )
            )
        return format_html(
            '<details class="role-picker">'
            "<summary>Staff roles: {}</summary>"
            '<div class="role-picker-body">{}</div>'
            "</details>",
            ", ".join(selected_labels) or "None selected",
            mark_safe("".join(cards)),
        )


class StoreUserChangeForm(UserChangeForm):
    """UserChangeForm plus the role-scoped staff management field.

    The raw ``groups`` M2M stays out deliberately: only the staff role Groups
    are exposed, so an admin cannot grant unmapped authority, and other group
    memberships survive saves. The queryset is narrowed per caller, so a caller
    who may not assign a role is never offered it.
    """

    staff_roles = forms.ModelMultipleChoiceField(
        queryset=Group.objects.none(),
        required=False,
        label="Staff roles",
        help_text="Pick what this person can do. Changing roles is confirmed "
        "and recorded.",
        widget=RoleCardsWidget,
    )

    def clean(self):
        cleaned_data = super().clean()
        roles = cleaned_data.get("staff_roles")
        target_is_staff = cleaned_data.get("is_staff", self.instance.is_staff)
        if roles and not target_is_staff:
            # Role groups grant staff API authority; on a non-staff account that
            # is an escalation channel.
            raise forms.ValidationError(
                "Staff roles can only be assigned to staff users."
            )
        return cleaned_data


class OrderInline(admin.TabularInline):
    model = Order
    extra = 0
    can_delete = False
    fields = ("id", "status", "total_amount", "created_at")
    readonly_fields = ("id", "status", "total_amount", "created_at")
    verbose_name = "Order"
    verbose_name_plural = "Orders (newest first)"
    ordering = ("-created_at",)

    def has_add_permission(self, request, obj=None):
        return False


# RoleAwareModelAdmin must come first so its capability methods win the MRO.
@admin.register(User)
class StoreUserAdmin(RoleAwareModelAdmin, DjangoUserAdmin):
    """Customer view plus the staff-roles management surface.

    Mutating a User row is privilege management, so every mutation rides
    ``staff.manage``; the roles field renders only for holders on staff users,
    and assigning the ``superadmin`` tier additionally needs
    ``platform.configure``.
    """

    form = StoreUserChangeForm
    capability_map = {
        "view": "customers.read",
        "add": "staff.manage",
        "change": "staff.manage",
        "delete": "staff.manage",
    }
    # DjangoUserAdmin's fieldsets with the raw groups M2M swapped for the
    # role-scoped field; the add view keeps add_fieldsets, which never offered groups.
    fieldsets = (
        (None, {"fields": ("username", "password")}),
        ("Personal info", {"fields": ("first_name", "last_name", "email")}),
        (
            "Staff roles",
            {"fields": ("account_summary", "staff_roles")},
        ),
        ("Multi-factor authentication", {"fields": ("mfa_controls",)}),
        ("Access", {"fields": ("is_active",)}),
        (
            "Advanced (Django permissions)",
            {
                "fields": ("is_staff", "is_superuser", "user_permissions"),
                "classes": ("collapse",),
            },
        ),
        ("Important dates", {"fields": ("last_login", "date_joined")}),
    )
    list_display = (
        "username",
        "email",
        "order_count",
        "spent_total",
        "is_active",
        "is_staff",
        "date_joined",
    )
    list_filter = ("is_active", "is_staff", "date_joined")
    search_fields = ("username", "email", "first_name", "last_name")
    inlines = (OrderInline,)

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is None:
            return fieldsets
        # Least privilege: the roles section exists only for staff.manage holders
        # on staff users; rebuild the tuple, never mutate class state. Your own
        # roles are never editable here, whatever your tier.
        drop = set()
        may_change = self._map_grants(request, "change")
        if not (may_change and obj.is_staff):
            drop |= {"account_summary", "staff_roles"}
        # A former staff member's device is still asked for, so can be reset.
        if not (may_change and (obj.is_staff or TOTPDevice.is_on_for(obj))):
            drop.add("mfa_controls")
        if self._is_self_edit(request, obj):
            drop.add("staff_roles")
            fieldsets = (
                ("Your own account", {"fields": ("self_edit_notice",)}),
            ) + tuple(fieldsets)
        if not drop:
            return fieldsets
        filtered = []
        for name, options in fieldsets:
            options = dict(options)
            if "fields" in options:
                fields = tuple(
                    field for field in options["fields"] if field not in drop
                )
                if not fields:
                    continue
                options["fields"] = fields
            filtered.append((name, options))
        return tuple(filtered)

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        # A declared field rides in every built form even when stripped here; the
        # POST gate and save_model guard refuse any off-flow use, so that is safe.
        if obj is not None and self._is_self_edit(request, obj):
            # Your own roles are read-only, so the field leaves the form entirely:
            # a posted value can then neither validate nor reach cleaned_data.
            form.base_fields.pop("staff_roles", None)
        elif obj is not None and self._map_grants(request, "change") and obj.is_staff:
            # Exactly the role groups, narrowed to what this caller may assign:
            # the refusal below is the authority, this keeps the offer honest.
            form.base_fields["staff_roles"].queryset = Group.objects.filter(
                name__in=self._assignable_roles(request)
            ).order_by("name")
            form.base_fields["staff_roles"].initial = obj.groups.filter(
                name__in=STAFF_ROLES
            )
        return form

    @staticmethod
    def _is_self_edit(request, obj):
        return obj is not None and obj.pk == request.user.pk

    def has_view_permission(self, request, obj=None):
        """``staff.manage`` holders see the account list too.

        The management tier needs to reach the rows it administers even though it
        holds no ``customers.read``; readers without either capability stay out.
        """
        return (
            request.user.is_superuser
            or user_has_capability(request.user, "customers.read")
            or user_has_capability(request.user, "staff.manage")
        )

    def has_delete_permission(self, request, obj=None):
        if self._is_self_edit(request, obj):
            return False
        return super().has_delete_permission(request, obj)

    def _assignable_roles(self, request):
        return tuple(
            role for role in STAFF_ROLES if user_may_assign_role(request.user, role)
        )

    def _holds_above_ceiling(self, request, obj):
        """Whether ``obj`` holds a role the caller could not have granted.

        Such an account may be reduced (deactivated), never reactivated or have
        its sign-in identity rewritten: either would hand out that role.
        """
        if obj is None or self._is_self_edit(request, obj):
            return False
        return bool(
            self._restricted_roles(request, obj.groups.filter(name__in=STAFF_ROLES))
        )

    def _desired_roles(self, request, held, submitted):
        """The submitted roles, plus held ones the caller cannot move.

        Those are never offered, so their absence from a POST means nothing.
        """
        return set(submitted) | {
            group
            for group in held
            if not user_may_assign_role(request.user, group.name)
        }

    def _restricted_roles(self, request, groups):
        return sorted(
            group.name
            for group in groups
            if not user_may_assign_role(request.user, group.name)
        )

    def _refuse_restricted_roles(self, request, groups):
        """Refuse a role change the caller has no authority to make.

        The check is on the diff in both directions — unminting the top tier is
        an escalation too — and it raises rather than silently dropping the role.
        A role may be refused for either the grant capability or the capability
        ceiling, so the message names the role and no internal identifier.
        """
        for role in self._restricted_roles(request, groups):
            raise PermissionDenied(
                f'You do not have permission to change the "{role}" role.'
            )

    # ``staff.manage`` covers every user row, including the Django superuser
    # trust anchor and the superadmin tier. The target-sensitive guard below
    # keeps a non-superuser from rewriting an account above its own tier; the
    # inherited per-user password view and the change form both ask
    # ``has_change_permission(request, obj)``.
    def _target_is_higher_tier(self, actor, obj):
        """Whether ``obj`` sits above the account ``actor`` may administer."""
        if obj is None or actor.is_superuser:
            return False
        if obj.is_superuser:
            return True
        if not obj.groups.filter(name=ROLE_SUPERADMIN).exists():
            return False
        return not user_may_assign_role(actor, ROLE_SUPERADMIN)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and not (
            self._target_is_higher_tier(request.user, obj)
        )

    def get_queryset(self, request):
        """Keep superuser rows out of a non-superuser's admin surface.

        The trust anchor is never an operational account an admin needs to
        see or search; hiding it also closes the row-level discovery that
        would otherwise lead to a password reset. The superuser keeps the
        unfiltered queryset.
        """
        queryset = super().get_queryset(request)
        if not request.user.is_superuser:
            queryset = queryset.exclude(is_superuser=True)
        order_count = (
            Order.objects.filter(user=OuterRef("pk"))
            .order_by()
            .values("user")
            .annotate(total=Count("pk"))
            .values("total")[:1]
        )
        spent_total = (
            Order.objects.filter(
                user=OuterRef("pk"),
                status__in=("confirmed", "shipped", "delivered"),
            )
            .order_by()
            .values("user")
            .annotate(total=Sum("total_amount"))
            .values("total")[:1]
        )
        return queryset.annotate(
            _order_count=Coalesce(
                Subquery(order_count, output_field=IntegerField()),
                0,
            ),
            _spent_total=Subquery(spent_total),
        )

    def user_change_password(self, request, id, form_url=""):
        """Guard the inherited per-user password-change view explicitly.

        ``get_object`` is queryset-filtered, so a superuser target would 404
        rather than reach ``has_change_permission``. Resolve the target
        unfiltered for the guard so the refusal is a 403, and so it runs
        before the form is validated or any password is written.
        """
        target = self.model._default_manager.filter(pk=unquote(str(id))).first()
        if self._target_is_higher_tier(
            request.user, target
        ) or self._holds_above_ceiling(request, target):
            raise PermissionDenied(
                "You do not have permission to change this account's password."
            )
        return super().user_change_password(request, id, form_url)

    # Non-superusers may reassign roles but never grant user flags: is_staff
    # opens the admin door and is_superuser is the trust anchor. Read-only keeps
    # them visible while excluding them from the form, so a crafted POST is ignored.
    PRIVILEGE_FLAGS = ("is_staff", "is_superuser", "user_permissions")

    def get_readonly_fields(self, request, obj=None):
        readonly = tuple(super().get_readonly_fields(request, obj)) + (
            "account_summary",
            "self_edit_notice",
            "mfa_controls",
        )
        if obj is not None and (
            not request.user.is_superuser or self._is_self_edit(request, obj)
        ):
            # Even a Django superuser may not rewrite its own flags: a self
            # lockout has no other door back in.
            readonly += self.PRIVILEGE_FLAGS
        if self._holds_above_ceiling(request, obj):
            readonly += ("username", "email")
            if not obj.is_active:
                readonly += ("is_active",)
        return readonly

    @admin.display(description="Your own account")
    def self_edit_notice(self, obj):
        """The plain-English reason your own roles are read-only here."""
        return SELF_EDIT_MESSAGE

    @admin.display(description="Status")
    def mfa_controls(self, obj):
        device = TOTPDevice.objects.filter(user=obj).first()
        if device is not None and device.is_active:
            state = "A device is enrolled."
        elif device is not None and device.replacing:
            state = "A replacement is unfinished, so sign-in waits for it."
        else:
            token = MFAEnrollmentToken.objects.filter(
                user=obj, expires_at__gt=timezone.now()
            ).first()
            state = (
                "Not enrolled; a token is waiting to be used."
                if token
                else "Not enrolled."
            )
        # An inactive account is refused by the actions themselves.
        former = obj.is_active and not may_enroll_mfa(obj)
        links = format_html_join(
            " | ",
            '<a href="{}">{}</a>',
            (
                (reverse("admin:auth_user_mfa", args=[obj.pk, action]), label)
                for action, (_, _, label, _) in MFA_ACTIONS.items()
                if not (former and action == "enrollment-token")
            ),
        )
        if former:
            state = f"{state} They are not staff: Reset MFA removes it."
        if _mfa_is_optional(obj):
            state = f"{state} Two-factor is optional for this account."
        return format_html("<p>{}</p><p>{}</p>", state, links)

    def get_urls(self):
        route = path(
            "<int:object_id>/mfa/<str:action>/",
            self.admin_site.admin_view(self.mfa_action_view),
            name="auth_user_mfa",
        )
        return [route, *super().get_urls()]

    @method_decorator(sensitive_variables("token"))
    def mfa_action_view(self, request, object_id, action):
        if not self._map_grants(request, "change") or action not in MFA_ACTIONS:
            raise PermissionDenied
        # get_object is queryset-filtered: a hidden account stays a 404.
        target = self.get_object(request, str(object_id))
        if target is None:
            raise Http404
        refusal_to, perform, label, warning = MFA_ACTIONS[action]
        refusal = refusal_to(request.user, target)
        if request.method == "POST" and not refusal:
            try:
                token = perform(request.user, target, request.POST.get("generation"))
            except Refused as refused:
                refusal = str(refused)
            else:
                if token is None:
                    self.message_user(
                        request,
                        "Two-factor was removed. This account is not staff, so "
                        "there is nothing to set up again.",
                    )
                    return HttpResponseRedirect(self._change_url(target))
                return self._redirect_with_token(
                    request, token, send_token_email(target, token)
                )
        context = {
            **self.admin_site.each_context(request),
            "title": label,
            "warning": warning,
            "optional": _mfa_is_optional(target),
            "target": target,
            "back_url": self._change_url(target),
            "refusal": refusal,
            "generation": FactorGeneration.of(target),
        }
        shown = None
        if request.method == "GET" and not refusal:
            shown = request.get_signed_cookie(
                MFA_TOKEN_COOKIE, None, salt=request.path, max_age=60
            )
        if shown:
            context["emailed"] = shown[0] == "1"
            context["token"] = shown[1:]
            context["enroll_url"] = storefront_enroll_url()
        response = TemplateResponse(
            request,
            "admin/mfa_action.html",
            context,
            status=403 if refusal else 200,
        )
        if shown:
            response.delete_cookie(
                MFA_TOKEN_COOKIE, path=request.path, samesite="Strict"
            )
        return response

    @sensitive_variables("token")
    def _redirect_with_token(self, request, token, emailed):
        """Redirect after POST, so reloading the page cannot act twice."""
        response = HttpResponseRedirect(request.path)
        response.set_signed_cookie(
            MFA_TOKEN_COOKIE,
            f"{int(emailed)}{token}",
            salt=request.path,
            max_age=60,
            path=request.path,
            httponly=True,
            secure=settings.SESSION_COOKIE_SECURE,
            samesite="Strict",
        )
        return response

    @admin.display(description="What this account can do")
    def account_summary(self, obj):
        """Plain-English summary of the roles held and the superuser bypass."""
        if obj is None:
            return ""
        roles = sorted(
            obj.groups.filter(name__in=STAFF_ROLES).values_list("name", flat=True)
        )
        notes = []
        if obj.is_superuser:
            notes.append(
                mark_safe(
                    "<p><strong>Django superuser:</strong> full access to the "
                    "admin, bypassing every role check.</p>"
                )
            )
        elif ROLE_SUPERADMIN in roles:
            notes.append(
                mark_safe(
                    "<p><strong>superadmin role holder:</strong> management tier "
                    "only (staff, settings and platform configuration). This is "
                    "not a Django superuser and does not bypass role checks.</p>"
                )
            )
        if roles:
            role_items = format_html_join(
                "",
                "<li><strong>{}</strong> — {}</li>",
                ((role_label(role), ROLE_DESCRIPTIONS.get(role, "")) for role in roles),
            )
            notes.append(
                format_html(
                    '<ul class="account-roles">{}</ul>',
                    role_items,
                )
            )
        else:
            notes.append(mark_safe("<p>No staff roles assigned.</p>"))
        notes.append(
            mark_safe('<p><a href="/admin/onboarding/">View the role matrix</a></p>')
        )
        return format_html(
            '<div class="account-summary">{}</div>',
            mark_safe("".join(notes)),
        )

    def save_model(self, request, obj, form, change):
        if "staff_roles" in form.cleaned_data and not self._map_grants(
            request, "change"
        ):
            # Defense in depth: role data reaching here means the caller bypassed
            # the view flow.
            raise PermissionDenied("Role changes require the staff.manage capability.")
        super().save_model(request, obj, form, change)
        self._apply_staff_roles(request, obj, form)

    def _apply_staff_roles(self, request, obj, form):
        """Sync the staff role groups, auditing each add/remove.

        Only role groups are diffed (other memberships survive), the escalation
        guard runs before a single row moves, and one structured event records
        the before/after sets alongside the per-direction LogEntry rows.
        """
        if "staff_roles" not in form.cleaned_data:
            return
        held = {g for g in obj.groups.all() if g.name in STAFF_ROLES}
        desired = set(form.cleaned_data["staff_roles"])
        if not self._is_self_edit(request, obj):
            desired = self._desired_roles(request, held, desired)
        if self._is_self_edit(request, obj):
            # Defense in depth: no one moves their own roles, whatever the path.
            if desired != held:
                raise PermissionDenied(SELF_EDIT_MESSAGE)
            return
        self._refuse_restricted_roles(request, held ^ desired)
        if held != desired:
            # #186: record the structured twin BEFORE the per-direction
            # log_change rows, so the generic admin mirror (common.admin)
            # sees it and does not add a second page row for this change.
            # The changeform view wraps this save in an atomic block, so
            # the event commits with the membership or rolls back with it.
            log_mutation(
                request,
                obj,
                AuditEvent.EventType.STAFF_ROLES_UPDATED,
                "staff_roles_updated",
                AuditEvent.Source.ADMIN,
                changes=[
                    (
                        "staff_roles",
                        sorted(group.name for group in held),
                        sorted(group.name for group in desired),
                    )
                ],
            )
        for group in sorted(held - desired, key=lambda g: g.name):
            obj.groups.remove(group)
            self.log_change(request, obj, f'Removed role "{group.name}".')
        for group in sorted(desired - held, key=lambda g: g.name):
            obj.groups.add(group)
            self.log_change(request, obj, f'Added role "{group.name}".')

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        # The seam of the shipped view flow, entered before the form is
        # validated: the only place that can stop the save before save_model runs.
        if request.method == "POST" and str(object_id) == str(request.user.pk):
            target = self.get_object(request, object_id)
            if self._self_privilege_change_attempted(request, target):
                raise PermissionDenied(SELF_EDIT_MESSAGE)
        pending = self._pending_role_change(request, object_id)
        if pending is not None:
            return self.render_confirmation(
                request,
                action_name=ROLE_CHANGE_ACTION,
                description=f"Change staff roles for {pending['username']}",
                objects=[pending["user"]],
                details=pending,
                warning=ROLE_CHANGE_WARNING,
                re_post=True,
                cancel_url=self._change_url(pending["user"]),
            )
        return super().changeform_view(request, object_id, form_url, extra_context)

    def _change_url(self, obj):
        """The change page the interstitial's Cancel link returns to."""
        meta = self.model._meta
        return reverse(
            f"admin:{meta.app_label}_{meta.model_name}_change", args=[obj.pk]
        )

    def _self_privilege_change_attempted(self, request, target):
        """Whether this POST tries to move the caller's own roles or user flags.

        Only a real difference counts, and an absent key is no difference: the
        self-edit form renders neither field, so a plain profile save posts
        nothing for them.
        """
        if target is None:
            return False
        if "staff_roles" in request.POST:
            held = set(target.groups.filter(name__in=STAFF_ROLES))
            submitted = {
                pk for pk in request.POST.getlist("staff_roles") if pk.isdigit()
            }
            desired = set(Group.objects.filter(pk__in=submitted, name__in=STAFF_ROLES))
            if desired != held:
                return True
        for flag in self.PRIVILEGE_FLAGS:
            if flag not in request.POST:
                continue
            if flag == "user_permissions":
                posted = {int(pk) for pk in request.POST.getlist(flag) if pk.isdigit()}
                if posted != set(target.user_permissions.values_list("pk", flat=True)):
                    return True
            elif bool(request.POST.get(flag)) != bool(getattr(target, flag)):
                return True
        return False

    def _pending_role_change(self, request, object_id):
        """The role add/remove this POST would commit, as a detail payload, or None.

        The check is a diff, never a presence test (an emptied multi-select sends
        no key at all, and that is a removal); the commit leg, callers without
        ``staff.manage``, self edits and non-staff targets return None so the
        ordinary view flow keeps its own guards.
        """
        if request.method != "POST" or object_id is None:
            return None
        if request.POST.get(CONFIRM_FIELD) == CONFIRMATION_YES:
            return None
        if not self._map_grants(request, "change"):
            return None
        target = self.get_object(request, object_id)
        if target is None or not target.is_staff:
            return None
        if self._is_self_edit(request, target):
            # A self edit never reaches the role interstitial; a real diff was
            # already refused above, and the form posts no roles on self.
            return None
        held = set(target.groups.filter(name__in=STAFF_ROLES))
        # The interstitial reports the diff, it does not validate it: the form's
        # queryset stays the authority on the commit leg.
        submitted = {pk for pk in request.POST.getlist("staff_roles") if pk.isdigit()}
        desired = self._desired_roles(
            request,
            held,
            Group.objects.filter(pk__in=submitted, name__in=STAFF_ROLES),
        )
        added = sorted(desired - held, key=lambda group: group.name)
        removed = sorted(held - desired, key=lambda group: group.name)
        # A change this caller may not commit gets the refusal now, not a
        # confirmation followed by one.
        self._refuse_restricted_roles(request, set(added) | set(removed))
        if not (added or removed):
            return None
        return {
            "user": target,
            "username": target.username,
            "summary": (
                f"{len(added)} role(s) to add, {len(removed)} to remove — each is "
                "audited separately under your name once confirmed"
            ),
            "rows": [
                {
                    "label": target.username,
                    "fields": [
                        ("Roles to add", self._role_names(added)),
                        ("Roles to remove", self._role_names(removed)),
                    ],
                    "items": [],
                }
            ],
        }

    @staticmethod
    def _role_names(groups):
        return ", ".join(group.name for group in groups) or "none"

    @admin.display(description="Orders")
    def order_count(self, obj):
        return obj._order_count

    @admin.display(description="Spent")
    def spent_total(self, obj):
        total = obj._spent_total
        return f"₹{total}" if total is not None else "₹0"


@admin.register(TOTPDevice)
class TOTPDeviceAdmin(RoleAwareModelAdmin):
    """Read-only register of enrolled MFA factors, answering whether an account
    has a working second factor without touching a database console.

    Nothing is writable, even through the superuser bypass: a hand-edited row
    could strip or plant a factor, and enrollment/disable have their own audited
    flows. ``secret`` appears in no field, column, filter or search target.
    """

    capability_map = {"view": "customers.read"}
    fields = (
        "user",
        "enabled",
        "confirmed_at",
        "last_used_counter",
        "trusted_until",
        "created_at",
    )
    # Pinning readonly to the view-only page's fields keeps even a superuser
    # from typing into it.
    readonly_fields = fields
    list_display = ("user", "enabled", "confirmed_at", "trusted_until", "created_at")
    list_filter = ("enabled",)
    search_fields = ("user__username", "user__email")
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
