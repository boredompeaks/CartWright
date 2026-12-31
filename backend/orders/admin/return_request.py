"""The staff half of a customer return."""

from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.http import HttpResponseRedirect

from common.admin import RoleAwareModelAdmin
from common.permissions import user_has_capability

from .. import refunds as refunds_core

# The order machine lives in orders.state; the return row and its own machine
# stay here, out of orders.state on purpose (that module is audited and holds
# the order dimensions only).
from ..models import (
    ReturnRequest,
    ReturnRequestLine,
    _allowed_from,
    return_transition_allowed,
)

# The return lifecycle's write seam: hooks (including the approval refund)
# run here rather than in the admin, so a future event layer can join the
# same seam.
from ..returns import (
    ReturnTransitionRefused,
    ensure_refund_capability,
    has_transition_hooks,
    refund_due_for_return,
    transition_return,
)
from .refund_wording import refund_progress

# The return-request surface: read is ``returns.read`` and every write is
# ``returns.write``, so a role can be given the queue without the decision.
RETURNS_READ = "returns.read"


RETURNS_WRITE = "returns.write"


RETURN_CAPABILITY_MAP = {
    "view": RETURNS_READ,
    # The CUSTOMER's ask, filed through the API seam; a hand-written row here
    # would be a return nobody asked for.
    "add": None,
    "change": RETURNS_WRITE,
    # Deleting one erases the review trail, so not even the superuser bypass
    # reaches the form.
    "delete": None,
}


class ReturnRequestAdminForm(forms.ModelForm):
    """The change form's machine check, and the operator's answer when it fails.

    Putting the check here rather than in ``save_model`` is deliberate: an
    aborted ``save_model`` still gets logged by Django's ``log_change``, which
    would leave a "Changed status" entry on a row that never moved. ``old`` is
    read under ``select_for_update()`` inside the view's transaction, and
    ``ReturnRequest.save`` re-checks the edge regardless, so the guarantee is
    engine-independent.
    """

    class Meta:
        model = ReturnRequest
        # The admin overrides this with its own field list; the declaration here
        # is what lets the form be built and unit-tested on its own.
        fields = ("status",)

    def clean_status(self):
        status = self.cleaned_data["status"]
        if not self.instance.pk:
            # The add form cannot be reached, so a row with no pk never gets
            # here; the guard keeps the lookup honest rather than raising
            # DoesNotExist.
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
    """Whether this changeform POST must run without Django's atomic wrapper.

    Only a POST that moves the return into a status with a before-save hook
    needs the unwrapped path: the hook may call a payment gateway, and an
    outer transaction would reduce the refund reservation's commit to a
    savepoint. Everything else keeps Django's normal wrapper.
    """
    if request.method == "POST":
        return has_transition_hooks(request.POST.get("status"), phase="before_save")
    return False


class ReturnRequestLineInline(admin.TabularInline):
    """The recorded quantities, read-only: the customer filed them through
    the API seam, and staff review them here rather than rewriting them."""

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
        # Django permission-checks inlines separately from the parent, and
        # no role carries ReturnRequestLine model permissions: without this
        # the rows would be invisible to the very staff the parent's
        # returns.read capability admits. Visibility follows the parent's
        # read capability; add/change/delete stay denied above.
        user = request.user
        return user.is_superuser or user_has_capability(user, RETURNS_READ)


@admin.register(ReturnRequest)
class ReturnRequestAdmin(RoleAwareModelAdmin):
    """The staff half of a return: review it, then walk it.

    The queue is the changelist and the decision is the ``status`` field,
    checked by ``ReturnRequestAdminForm.clean_status`` and again by
    ``ReturnRequest.save``; the customer's own input renders read-only. There is
    deliberately no scoped second door, and no ``list_editable`` cell or bulk
    action, so the change form is the ONE admin write path.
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
    # The order reference is how staff find the request; the pk is here for the
    # same reason RefundAdmin carries it.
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
        # The line inline is a read-only display: it has nothing to submit,
        # so it joins only the rendered form. Excluding it on POST keeps
        # the one-field status POST contract (and the transition seam it
        # drives) free of inline management-form requirements.
        if request.method == "POST":
            return []
        return super().get_inline_instances(request, obj)

    def has_add_permission(self, request):
        return False  # asked for by the customer, never hand-written

    def has_delete_permission(self, request, obj=None):
        return False  # the review trail is never erased

    @admin.display(description="Refund")
    def refund_label(self, return_request):
        """The refund's id, never its amount or kind.

        ``Refund.__str__`` carries the money, and support has returns.write
        without refunds.create; rendering the FK directly would widen what
        this queue shows beyond the refund capability.
        """
        if return_request.refund_id is None:
            return "—"
        return f"Refund #{return_request.refund_id}"

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        """Run hooked moves without Django's outer transaction.

        Django wraps an admin POST in one ``transaction.atomic()``. The
        approval hook calls the two-phase refund writer, whose PENDING
        reservation must be committed BEFORE the gateway call; an outer
        transaction would reduce that commit to a savepoint and let a later
        rollback erase a refund the provider already moved. So a status
        with a before-save hook runs the same view without the wrapper;
        :func:`transition_return` keeps the status write itself atomic and
        re-checks it under the row lock. Other statuses keep Django's
        wrapper unchanged.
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
        """Route the status move through the lifecycle seam.

        The form already checked the edge for the operator; the seam
        re-checks it under the row lock, runs the target status's hooks
        (the approval refund) and writes the status and its refund link
        together.
        """
        old = None
        if change:
            old = (
                ReturnRequest.objects.filter(pk=obj.pk)
                .values_list("status", flat=True)
                .first()
            )
        if old is None:
            # Add is disabled, but keep the base behaviour if that ever
            # changes rather than inventing a transition.
            return super().save_model(request, obj, form, change)

        # The due check computes the return gross, which since #114 slice 2
        # refuses inexact amounts with RefundRefused; surface that through
        # the same ReturnTransitionRefused channel changeform_view already
        # turns into an operator message, instead of a 500.
        try:
            refund_due = (
                old != ReturnRequest.Status.APPROVED
                and obj.status == ReturnRequest.Status.APPROVED
                and refund_due_for_return(obj)
            )
        except refunds_core.RefundRefused as exc:
            raise ReturnTransitionRefused(exc.message) from exc
        if refund_due:
            # Approval is the money move now, so it carries the same
            # capability as direct refund issuance; returns.write alone
            # must not become a refund backdoor. The hook checks again at
            # the seam, so a balance that changes between this early check
            # and the refund call cannot slip past it.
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
                f"refund #{saved.refund_id} is linked and "
                f"{refund_progress(saved.refund)}.",
                messages.SUCCESS,
            )
