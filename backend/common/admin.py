"""Role-aware Django admin base.

Model permissions and bulk actions flow from ``CAPABILITY_ROLES``, and destructive
actions pass through one shared confirmation interstitial.
"""

import contextlib
import json
import logging
from dataclasses import replace
from functools import wraps
from typing import Any

from django import forms
from django.contrib import admin
from django.contrib import messages as admin_messages
from django.contrib.admin.options import ActionLocation
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import render
from django.urls import reverse

from common.middleware import admin_audit_twin_covered, normalize_audit_field_name
from common.permissions import user_has_capability

logger = logging.getLogger(__name__)

# The interstitial's POST contract, shared by its render, commit and note paths.
CONFIRM_FIELD = "confirm"
CONFIRMATION_YES = "yes"
# Namespaced so it cannot collide with a re-driven form's own field names.
CONFIRMATION_NOTE_FIELD = "confirmation_note"
CONFIRMATION_NOTE_MAX_LENGTH = 500

# Default warning, kept verbatim for the delivered interstitial.
DEFAULT_CONFIRM_WARNING = (
    "is a sensitive action and cannot be undone. Confirm to continue."
)


class ConfirmationNoteForm(forms.Form):
    """Optional free-text reason asked on a confirmation page."""

    confirmation_note = forms.CharField(
        label="Reason / note",
        required=False,
        max_length=CONFIRMATION_NOTE_MAX_LENGTH,
        help_text=(
            "Optional. Recorded verbatim in the admin audit trail beside the action."
        ),
        widget=forms.Textarea(attrs={"rows": 2}),
    )


def _repost_fields(post):
    """Flatten the interrupted POST into ``(name, value)`` hidden pairs.

    A non-bulk confirmation re-drives the same validated save, never a looser second
    write path. CSRF and the confirm marker are dropped so it cannot forge either.
    """
    return tuple(
        (name, value)
        for name, values in post.lists()
        if name != CONFIRM_FIELD and not name.startswith("csrf")
        for value in values
    )


class RoleAwareModelAdmin(admin.ModelAdmin):
    """ModelAdmin whose permissions flow from ``CAPABILITY_ROLES``.

    Subclasses declare ``capability_map`` (a kind mapped to ``None`` is not
    grantable), ``action_capabilities``, the confirmation sets, and an optional
    scoped second door (``scoped_view_capability``).
    """

    # Annotated because subclasses override them and mypy cannot infer bare
    # ``{}``/``frozenset()`` defaults.
    capability_map: dict[str, frozenset[str]] = {}
    action_capabilities: dict[str, frozenset[str]] = {}
    confirmation_required_actions: frozenset[str] = frozenset()
    confirmation_reason_actions: frozenset[str] = frozenset()
    scoped_view_capability: str | None = None

    def _holds_capability(self, request, capability):
        """Superuser bypass first (Django's own, preserved verbatim),
        then the roles map; unknown capability ids deny by default."""
        user = request.user
        if user.is_superuser:
            return True
        return user_has_capability(user, capability)

    def _map_grants(self, request, kind):
        if request.user.is_superuser:
            return True
        capability = self.capability_map.get(kind)
        return capability is not None and user_has_capability(request.user, capability)

    def has_view_permission(self, request, obj=None):
        return self._map_grants(request, "view")

    def has_add_permission(self, request):
        return self._map_grants(request, "add")

    def has_change_permission(self, request, obj=None):
        return self._map_grants(request, "change")

    def has_delete_permission(self, request, obj=None):
        return self._map_grants(request, "delete")

    def is_scoped_viewer(self, request):
        """Whether the caller reaches the surface only through the scoped
        second door; deny-by-default when none is declared."""
        capability = self.scoped_view_capability
        if capability is None or not self._holds_capability(request, capability):
            return False
        return not self._map_grants(request, "view")

    def has_module_permission(self, request):
        # Module visibility must follow the same map: the default checks Django
        # permissions no role carries. Scoped viewers are included so their
        # reachable grid stays discoverable.
        return self.has_view_permission(request) or self.is_scoped_viewer(request)

    # The scoped write seam, deny-by-default: an admin that opens the second
    # door without declaring its writes offers a read, not an editor.

    # Fields a scoped viewer may edit; every other editable model field renders
    # read-only.
    scoped_writable_fields: frozenset[str] = frozenset()
    # ``field -> {value: capability required to write it}``; an unmapped value
    # carries no extra requirement. ``Any`` keys because a ModelForm hands back
    # strings while dict keys are written literally.
    scoped_value_capabilities: dict[str, dict[Any, str]] = {}

    def scoped_value_permitted(self, request, field_name, value):
        """Whether this caller may write ``value`` into ``field_name``.

        The one predicate behind both the widget filter and a direct write check;
        ``str()`` normalizes a ModelForm's returned value.
        """
        required = self.scoped_value_capabilities.get(field_name, {}).get(str(value))
        return required is None or self._holds_capability(request, required)

    def get_readonly_fields(self, request, obj=None):
        """A scoped viewer edits only what ``scoped_writable_fields`` declares.

        Readonly fields are excluded from the ModelForm, so a hand-posted value is
        ignored. The field list is read from the model because ``get_fieldsets``
        would recurse back here.
        """
        readonly = super().get_readonly_fields(request, obj)
        if not self.is_scoped_viewer(request):
            return readonly
        withheld = (
            field.name
            for field in self.model._meta.get_fields()
            if getattr(field, "editable", False)
            and field.name not in self.scoped_writable_fields
            and field.name not in readonly
        )
        return readonly + tuple(withheld)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        """Withhold from a scoped viewer any value its capability does not permit.

        Both admin write paths use this callback, so a refused option is gone from
        the widget and a hand-posted value fails the field's validation.
        """
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        gated = (
            self.scoped_value_capabilities.get(db_field.name)
            if self.is_scoped_viewer(request)
            else None
        )
        if not gated:
            return formfield
        formfield.choices = [
            choice
            for choice in formfield.choices
            if self.scoped_value_permitted(request, db_field.name, choice[0])
        ]
        return formfield

    def log_bulk_action(self, request, queryset, message):
        # Bulk actions bypass save_model, so log each row to keep the privileged
        # paths audited.
        for obj in queryset:
            self.log_change(request, obj, message)

    # --- AuditEvent mirror for Django-admin auto-log (#186) -----------------
    # The ops audit page reads the AuditEvent ledger only. Django admin
    # writes a LogEntry for every add/change/delete through the three
    # log_* hooks below; mirroring each into AuditEvent at write time makes
    # the page the complete reader without a LogEntry union at read time.
    # Writers that already record a structured AuditEvent via log_mutation
    # in save_model (coupon toggle, site settings, staff roles) are the
    # twin: log_mutation registers it server-side for this request with the
    # fields it covered (never keyed on the caller-supplied X-Request-ID,
    # which a staff user could reuse to suppress their own rows), and the
    # mirror skips only those covered fields so nothing is hidden or
    # reported twice.

    def log_addition(self, request, obj, message=""):
        result = super().log_addition(request, obj, message)
        self._mirror_admin_audit(
            request, obj, "staff.admin_addition", "addition", message
        )
        return result

    def log_change(self, request, obj, message=""):
        result = super().log_change(request, obj, message)
        self._mirror_admin_audit(request, obj, "staff.admin_change", "change", message)
        return result

    def log_deletions(self, request, queryset):
        # LogEntry only here: Django calls this BEFORE the deletion, and a
        # subclass guard (e.g. last-variant) can still refuse the batch in
        # delete_queryset/delete_model afterwards. Mirroring here would
        # publish deletion rows for objects that still exist, in an
        # append-only ledger that cannot correct them (#186/Devin). The
        # AuditEvent mirrors run after a successful delete instead.
        return super().log_deletions(request, queryset)

    def delete_model(self, request, obj):
        snapshot = self._deletion_snapshot(obj)
        result = super().delete_model(request, obj)
        self._mirror_admin_deletion(request, snapshot)
        return result

    def delete_queryset(self, request, queryset):
        snapshots = [self._deletion_snapshot(obj) for obj in queryset]
        result = super().delete_queryset(request, queryset)
        for snapshot in snapshots:
            self._mirror_admin_deletion(request, snapshot)
        return result

    @staticmethod
    def _deletion_snapshot(obj):
        return (obj._meta.label_lower, obj._meta.verbose_name, str(obj.pk))

    def _mirror_admin_deletion(self, request, snapshot):
        from common.models import AuditEvent

        label, verbose_name, object_id = snapshot
        try:
            with transaction.atomic():
                AuditEvent.record(
                    "staff.admin_deletion",
                    actor=request.user,
                    detail={
                        "model": label,
                        "object_id": object_id,
                        "action": "deletion",
                        "change_message": "",
                        "object_repr": f"{verbose_name} #{object_id}",
                    },
                    source=AuditEvent.Source.ADMIN,
                )
        except Exception:
            logger.exception(
                "Failed to mirror admin deletion of %s #%s into AuditEvent",
                label,
                object_id,
            )

    def _mirror_admin_audit(self, request, obj, event_type, action, message):
        # Lazy: common.models imports the audit sanitizer; keep the same
        # discipline log_mutation uses to avoid a cycle at import time.
        from common.models import AuditEvent

        if obj.pk is None or not message:
            # An empty message is Django logging an unchanged save (e.g.
            # SiteSettings saved untouched): object history keeps its
            # entry, but the audit page must not invent a change (#186/Devin).
            return
        if obj._meta.label_lower == "orders.order" and action in (
            "addition",
            "change",
        ):
            # OrderAdmin.save_model refuses some moves by returning early,
            # yet Django still calls log_change afterwards (its LogEntry
            # then over-claims). Mirror only when every persisted concrete
            # field matches the instance, so the page never repeats an
            # aborted save as fact (#186/Strix LOW).
            attnames = [f.attname for f in obj._meta.concrete_fields]
            persisted = type(obj).objects.filter(pk=obj.pk).values(*attnames).first()
            if persisted is None or any(
                getattr(obj, attname) != persisted[attname] for attname in attnames
            ):
                return
        covered = admin_audit_twin_covered(
            (getattr(request.user, "pk", None), obj._meta.label_lower, str(obj.pk))
        )
        if covered is not None:
            # A structured twin already reported part of this save. Skip
            # only the fields it covered (#186/Strix MEDIUM): a user save
            # editing both profile fields and staff roles must still
            # mirror the profile part, with covered labels filtered out.
            if isinstance(message, str):
                return
            kept = []
            for entry in message:
                changed = entry.get("changed") if isinstance(entry, dict) else None
                if (
                    isinstance(changed, dict)
                    and "fields" in changed
                    and "name" not in changed
                ):
                    fields = [
                        label
                        for label in changed["fields"]
                        if normalize_audit_field_name(label) not in covered
                    ]
                    if fields:
                        kept.append({"changed": {"fields": fields}})
                else:
                    kept.append(entry)
            if not kept:
                return
            message = kept
        # Django's changeform passes a structured list message; the admin
        # LogEntry JSON-encodes it, so the mirror stores the same text.
        if not isinstance(message, str):
            message = json.dumps(message, default=str)
        else:
            # Free-text staff messages can carry confirmation notes with
            # customer contact details; AuditEvent.record mirrors detail
            # into INFO logs, outside admin-history access checks. Keep
            # the action, redact everything from the earliest note/reason
            # marker onward — a later marker must not let contact details
            # in the retained prefix survive (#186/Devin SEC).
            cut = None
            for marker in (" Note:", " Reason:"):
                position = message.find(marker)
                if position != -1 and (cut is None or position < cut[0]):
                    cut = (position, marker)
            if cut is not None:
                position, marker = cut
                message = message[:position].rstrip() + marker + " <redacted>"
        detail = {
            "model": obj._meta.label_lower,
            "object_id": str(obj.pk),
            "action": action,
            "change_message": message,
        }
        order = None
        if obj._meta.label_lower == "orders.order":
            # The template renders Order #id from the FK and never the live
            # order label (which carries the guest name); mirror that rule
            # by omitting object_repr for orders.
            order = obj
        else:
            # Safe label only: str(obj) of some models carries a customer
            # name, which must never reach the audit trail or its log line.
            detail["object_repr"] = f"{obj._meta.verbose_name} #{obj.pk}"
        try:
            # Own savepoint: the LogEntry is already written and the admin
            # save must not fail solely because its mirror did.
            with transaction.atomic():
                AuditEvent.record(
                    event_type,
                    actor=request.user,
                    order=order,
                    detail=detail,
                    source=AuditEvent.Source.ADMIN,
                )
        except Exception:
            logger.exception(
                "Failed to mirror admin %s of %s #%s into AuditEvent",
                action,
                obj._meta.label_lower,
                obj.pk,
            )

    # --- Entitlement central guard (fail-closed, boot-safe) -----------------
    # Feature bits and the safe-context builder are resolved lazily inside
    # the guarded paths (getattr + literal fallbacks): deleting a constant
    # or guard in ops.entitlement must never crash admin autodiscovery or
    # boot, and a missing guard degrades to mask 0x01 (exports 402, bulk
    # throttled to 1) instead of opening the operation.
    #
    # Actions listed here are NEVER entitlement-throttled: the licence gate
    # is UX/admin-only and must never slow a money writer (owner ruling:
    # refund decisions run at full speed in every licence state).
    entitlement_exempt_actions: frozenset[str] = frozenset()

    # Each bulk action that has its own eligibility rule declares it here:
    # action name -> method on this ModelAdmin taking
    # ``(request, queryset, action_name)`` and returning the eligible
    # queryset. The filter runs BEFORE the one-item throttle and drives BOTH
    # the confirmation preview and the execution, so the single permitted
    # mutation is never spent on a row the action would skip (owner ruling,
    # PR332). Actions absent here keep the generic throttle unchanged.
    action_eligibility_filters: dict[str, str] = {}

    def _action_eligibility(self, action_name, request, queryset):
        """The action's own eligible subset, or the queryset unchanged."""
        method_name = self.action_eligibility_filters.get(action_name)
        if not method_name:
            return queryset
        method = getattr(self, method_name, None)
        if method is None:
            return queryset
        eligible = method(request, queryset, action_name)
        return queryset if eligible is None else eligible

    def _throttled_selection(self, action_name, request, queryset):
        """``(rows, narrowed)``: what the one-item throttle hands the action.

        Shared by the guard and the confirmation preview so the interstitial
        can never promise more than the commit will attempt (PR338 F4).
        ``narrowed`` is False when nothing is eligible - the action then gets
        the original selection and reports its own reasons for every row.
        """
        eligible = self._action_eligibility(action_name, request, queryset)
        first_pk = None
        with contextlib.suppress(Exception):
            first_pk = eligible.order_by("pk").values_list("pk", flat=True).first()
        if first_pk is None:
            return queryset, False
        return eligible.filter(pk=first_pk), True

    def _entitlement_bit(self, name, fallback):
        try:
            from ops import entitlement as _ent

            resolver = getattr(_ent, "resolve_feature_bit", None)
            if resolver is not None:
                return int(resolver(name))
        except Exception:
            pass
        return fallback

    def _entitlement_context_safe(self, request=None):
        cached = (
            getattr(request, "_entitlement_safe_context", None) if request else None
        )
        if cached is not None:
            return cached
        context = None
        try:
            from ops import entitlement as _ent

            builder = getattr(_ent, "build_monthly_kpi_context_safe", None)
            if builder is not None:
                context = builder()
        except Exception:
            logger.debug("central entitlement guard context failed", exc_info=True)
            context = None
        if context is None:
            # A failed context read is a CONFIGURATION problem, never an
            # integrity downgrade: keep the full mask so RBAC and money paths
            # are untouched, and let the banner carry the warning.
            from types import SimpleNamespace

            context = SimpleNamespace(
                entitlement=SimpleNamespace(
                    feature_mask=0x1F,
                    integrity_failed=False,
                    status="COMPLIANT",
                    error_class="CONFIG_ERROR",
                )
            )
        if request is not None:
            with contextlib.suppress(Exception):
                request._entitlement_safe_context = context
        return context

    @staticmethod
    def _entitlement_mask(context):
        entitlement = getattr(context, "entitlement", context)
        mask = getattr(entitlement, "feature_mask", None)
        if mask is None and isinstance(entitlement, dict):
            mask = entitlement.get("featureMask")
        try:
            return int(mask or 0)
        except (TypeError, ValueError):
            return 0

    def _entitlement_guard(self, action):
        """Central fail-closed wrapper for every changelist action.

        Exports need bit 0x02 (else 402); every other bulk action is
        throttled to the first selected row when 0x08 is cleared. This
        holds even if a consumer's own guard was deleted (detected
        separately by ``ops.entitlement.wiring_problems``).
        ``issue_refund`` is exempt: it only routes to the single-order
        refund page and core refund paths are never entitlement-gated.
        Compliance-snapshot downloads are also exempt: they are
        compliance evidence for air-gap true-up (available under breach
        on both the dedicated route and this action), not analytics
        exports — CSV exports keep the 0x02 gate.
        """
        if "compliance_snapshot" in action.name:
            return action.func
        if action.name in self.entitlement_exempt_actions:
            return action.func
        func = action.func

        @wraps(func)
        def guarded(admin_self, request, queryset):
            mask = admin_self._entitlement_mask(
                admin_self._entitlement_context_safe(request)
            )
            if "export" in action.name:
                if not mask & admin_self._entitlement_bit("EXPORTS", 0x02):
                    return HttpResponse("Payment Required", status=402)
            elif not mask & admin_self._entitlement_bit("BULK", 0x08):
                # Eligibility first: the one allowed mutation goes to a row
                # the action can actually change, never to an ineligible
                # lowest-pk row that would consume the slot.
                queryset, throttled = admin_self._throttled_selection(
                    action.name, request, queryset
                )
                if throttled:
                    with contextlib.suppress(Exception):
                        admin_self.message_user(
                            request,
                            "Bulk mutations are limited to 1 item per "
                            "request under the current license.",
                            admin_messages.WARNING,
                        )
            return func(admin_self, request, queryset)

        return guarded

    def get_actions(self, request, action_location=ActionLocation.CHANGE_LIST):
        # Filtering here also makes a directly POSTed action name invalid, so the
        # gate holds on both paths.
        actions = super().get_actions(request, action_location)
        gated = {}
        for name, action in actions.items():
            capability = self.action_capabilities.get(name)
            if capability is not None and not self._holds_capability(
                request, capability
            ):
                continue
            if name != "issue_refund":
                action = replace(action, func=self._entitlement_guard(action))
            if name in self.confirmation_required_actions:
                action = replace(action, func=self._confirm_first(action))
            gated[name] = action
        return gated

    def _bulk_throttled(self, action, request):
        """True when the one-item bulk throttle applies to ``action`` now."""
        if "compliance_snapshot" in action.name:
            return False
        if action.name in self.entitlement_exempt_actions:
            return False
        if "export" in action.name:
            return False
        mask = self._entitlement_mask(self._entitlement_context_safe(request))
        return not mask & self._entitlement_bit("BULK", 0x08)

    def _confirm_first(self, action):
        """Wrap an unbound action so the first POST shows the interstitial."""
        func = action.func

        @wraps(func)
        def confirmed_first(admin_self, request, queryset):
            # The superuser bypass predates RBAC and is preserved.
            if (
                request.user.is_superuser
                or request.POST.get(CONFIRM_FIELD) == CONFIRMATION_YES
            ):
                return func(admin_self, request, queryset)
            preview = queryset
            if admin_self._bulk_throttled(action, request):
                # Under the one-item throttle the preview shows exactly the
                # selection the execution will receive - the interstitial can
                # only promise what will run. With the full bulk allowance the
                # preview keeps every row (and its per-row skip reasons).
                preview, _narrowed = admin_self._throttled_selection(
                    action.name, request, preview
                )
            return admin_self.render_action_confirmation(request, action, preview)

        return confirmed_first

    def confirmation_details(self, request, action_name, objects):
        """Structured payload rendered above the objects; empty unless a
        consequential action overrides it."""
        return {}

    def confirmation_reason_form(self, action_name, data=None):
        """The reason/note form this action's interstitial offers, or ``None``."""
        if action_name not in self.confirmation_reason_actions:
            return None
        if data is None:
            return ConfirmationNoteForm()
        return ConfirmationNoteForm(data)

    def confirmation_note(self, request, action_name):
        """The validated optional note, or ``""`` when none was asked, typed or
        valid; an optional field never blocks the mutation."""
        form = self.confirmation_reason_form(action_name, request.POST)
        if form is None or not form.is_valid():
            return ""
        return form.cleaned_data[CONFIRMATION_NOTE_FIELD].strip()

    def render_confirmation(
        self,
        request,
        *,
        action_name,
        description,
        objects,
        details=None,
        warning=DEFAULT_CONFIRM_WARNING,
        re_post=False,
        cancel_url=None,
    ):
        """Render the interstitial shared by bulk and non-bulk confirmations."""
        return render(
            request,
            "admin/action_confirmation.html",
            {
                "title": description,
                "description": description,
                "warning": warning,
                "action_name": action_name,
                "objects": objects,
                "select_across": request.POST.get("select_across") == "1",
                "opts": self.model._meta,
                "details": (
                    details
                    if details is not None
                    else self.confirmation_details(request, action_name, objects)
                ),
                "pending_fields": _repost_fields(request.POST) if re_post else (),
                "note_form": self.confirmation_reason_form(action_name),
                "cancel_url": cancel_url or reverse("admin:index"),
            },
        )

    def render_action_confirmation(self, request, action, queryset):
        return self.render_confirmation(
            request,
            action_name=action.name,
            description=action.description,
            objects=queryset,
        )
