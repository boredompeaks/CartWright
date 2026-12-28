from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.http import HttpResponseRedirect

from common.admin import RoleAwareModelAdmin
from common.permissions import user_has_capability

from .. import refunds as refunds_core

# The return machine lives on the model, deliberately not in orders.state.
from ..models import (
    ReturnRequest,
    ReturnRequestLine,
    _allowed_from,
    return_transition_allowed,
)

# Transitions and their hooks (including the approval refund) run in this seam.
from ..returns import (
    ReturnTransitionRefused,
    ensure_refund_capability,
    has_transition_hooks,
    refund_due_for_return,
    transition_return,
)

# Read and write are separate so a role can see the queue without deciding.
RETURNS_READ = "returns.read"
RETURNS_WRITE = "returns.write"

RETURN_CAPABILITY_MAP = {
    "view": RETURNS_READ,
    # The customer's ask, filed through the API; a hand-written row is a return
    # nobody asked for.
    "add": None,
    "change": RETURNS_WRITE,
    # Deleting erases the review trail, so not even a superuser can.
    "delete": None,
}


class ReturnRequestAdminForm(forms.ModelForm):
    """The machine check lives here, not in save_model: an aborted save_model
    is still logged by log_change as a change that never happened. Reads old
    under select_for_update; ReturnRequest.save re-checks the edge.
    """

    class Meta:
        model = ReturnRequest
        fields = ("status",)

    def clean_status(self):
        status = self.cleaned_data["status"]
        if not self.instance.pk:
            # Unreachable (add is disabled); avoids DoesNotExist for a row with
            # no pk.
            return status
        with transaction.atomic():
            old = (
                ReturnRequest.objects.select_for_update()
                .get(pk=self.instance.pk)
                .status
            )
        if not return_transition_allowed(old, status):
            raise forms.ValidationError(
                f"A return request cannot move from '{old}' to '{status}'. "
                f"Allowed from '{old}': {_allowed_from(old)}."
            )
        return status


def _needs_unwrapped_changeform(request):
    """True only for a POST into a status with a before-save hook: it may call
    a gateway, and an outer transaction would turn the refund reservation's
    commit into a savepoint.
    """
    if request.method == "POST":
        return has_transition_hooks(request.POST.get("status"), phase="before_save")
    return False


class ReturnRequestLineInline(admin.TabularInline):
    """The customer's recorded quantities, read-only."""

    model = ReturnRequestLine
    extra = 0
    fields = ("order_item", "quantity_returned", "created_at")
    readonly_fields = fields
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        # Django checks inline permissions separately and no role holds line
        # model permissions, so without this the rows are invisible to
        # returns.read staff.
        user = request.user
        return user.is_superuser or user_has_capability(user, RETURNS_READ)


@admin.register(ReturnRequest)
class ReturnRequestAdmin(RoleAwareModelAdmin):
    """Review a return and walk its status. No scoped door, list_editable or
    bulk action: the change form is the one admin write path.
    """

    form = ReturnRequestAdminForm
    inlines = (ReturnRequestLineInline,)
    capability_map = RETURN_CAPABILITY_MAP
    list_display = (
        "id",
        "order",
        "status",
        "refund_label",
        "reason_code",
        "created_at",
        "updated_at",
    )
    list_filter = ("status", "reason_code", "created_at")
    # Staff find a request by order reference; pk for parity with RefundAdmin.
    search_fields = ("id", "order__id", "order__order_number", "reason_code")
    readonly_fields = (
        "order",
        "refund_label",
        "reason_code",
        "reason_note",
        "delivered_at",
        "received_at",
        "created_at",
        "updated_at",
    )
    date_hierarchy = "created_at"

    def get_inline_instances(self, request, obj=None):
        # Read-only inline: leave it off POST so the one-field status POST
        # needs no management-form data.
        if request.method == "POST":
            return []
        return super().get_inline_instances(request, obj)

    def has_add_permission(self, request):
        return False  # asked for by the customer, never hand-written

    def has_delete_permission(self, request, obj=None):
        return False  # the review trail is never erased

    @admin.display(description="Refund")
    def refund_label(self, return_request):
        """The refund's id only. Refund.__str__ carries money, and support
        holds returns.write without refunds.create.
        """
        if return_request.refund_id is None:
            return "—"
        return f"Refund #{return_request.refund_id}"

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        """Run hooked moves without Django's atomic wrapper. The approval
        hook's two-phase refund must commit its PENDING reservation before the
        gateway call, or a later rollback could erase a refund the provider
        already made. transition_return keeps the status write atomic and re-
        checks under lock.
        """
        try:
            if _needs_unwrapped_changeform(request):
                return self._changeform_view(
                    request, object_id, form_url, extra_context
                )
            return super().changeform_view(request, object_id, form_url, extra_context)
        except ReturnTransitionRefused as refused:
            self.message_user(request, str(refused), messages.ERROR)
            return HttpResponseRedirect(request.path)

    def save_model(self, request, obj, form, change):
        """Route the move through the lifecycle seam, which re-checks the edge
        under lock and runs hooks (the approval refund).
        """
        old = None
        if change:
            old = (
                ReturnRequest.objects.filter(pk=obj.pk)
                .values_list("status", flat=True)
                .first()
            )
        if old is None:
            # Add is disabled; keep base behaviour rather than invent a
            # transition.
            return super().save_model(request, obj, form, change)

        # #114 slice 2: the due check refuses inexact amounts with
        # RefundRefused; surface it as a message, not a 500.
        try:
            refund_due = (
                old != ReturnRequest.Status.APPROVED
                and obj.status == ReturnRequest.Status.APPROVED
                and refund_due_for_return(obj)
            )
        except refunds_core.RefundRefused as exc:
            raise ReturnTransitionRefused(exc.message) from exc
        if refund_due:
            # Approval moves money, so it needs the refund capability:
            # returns.write must not be a refund backdoor. The hook re-checks,
            # so a balance change in between cannot slip past.
            ensure_refund_capability(request.user, obj)

        saved = transition_return(
            request,
            obj,
            from_status=old,
            to_status=obj.status,
        )
        if saved.refund_id is not None and old != saved.status:
            self.message_user(
                request,
                f"Return request #{saved.pk} is now '{saved.status}'; "
                f"refund #{saved.refund_id} is linked.",
                messages.SUCCESS,
            )
