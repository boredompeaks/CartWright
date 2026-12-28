from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.http import HttpResponseRedirect

from common.admin import RoleAwareModelAdmin
from common.permissions import user_has_capability

from .. import refunds as refunds_core
from ..models import (
    ReturnRequest,
    ReturnRequestLine,
    _allowed_from,
    return_transition_allowed,
)
from ..returns import (
    ReturnTransitionRefused,
    ensure_refund_capability,
    has_transition_hooks,
    refund_due_for_return,
    transition_return,
)

RETURNS_READ = "returns.read"
RETURNS_WRITE = "returns.write"

RETURN_CAPABILITY_MAP = {
    "view": RETURNS_READ,
    "add": None,
    "change": RETURNS_WRITE,
    "delete": None,
}


class ReturnRequestAdminForm(forms.ModelForm):
    """Checks the move here: a refusal in save_model would still be logged."""

    class Meta:
        model = ReturnRequest
        fields = ("status",)

    def clean_status(self):
        status = self.cleaned_data["status"]
        if not self.instance.pk:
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

    # No role holds line model permissions; follow the parent's read capability.
    def has_view_permission(self, request, obj=None):
        user = request.user
        return user.is_superuser or user_has_capability(user, RETURNS_READ)


@admin.register(ReturnRequest)
class ReturnRequestAdmin(RoleAwareModelAdmin):
    """Staff review a return and walk its status; the change form is the only write."""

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

    # The display-only inline would add management-form fields to the POST.
    def get_inline_instances(self, request, obj=None):
        if request.method == "POST":
            return []
        return super().get_inline_instances(request, obj)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    # The amount stays hidden: returns staff may lack refunds.create.
    @admin.display(description="Refund")
    def refund_label(self, return_request):
        if return_request.refund_id is None:
            return "—"
        return f"Refund #{return_request.refund_id}"

    # Refund hooks call the gateway, so their reservation must really commit:
    # those moves run without Django's outer transaction.
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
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
        old = None
        if change:
            old = (
                ReturnRequest.objects.filter(pk=obj.pk)
                .values_list("status", flat=True)
                .first()
            )
        if old is None:
            return super().save_model(request, obj, form, change)

        try:
            refund_due = (
                old != ReturnRequest.Status.APPROVED
                and obj.status == ReturnRequest.Status.APPROVED
                and refund_due_for_return(obj)
            )
        except refunds_core.RefundRefused as exc:
            raise ReturnTransitionRefused(exc.message) from exc
        if refund_due:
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
