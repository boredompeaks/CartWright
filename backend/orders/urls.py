from django.urls import path

from .views.checkout import (
    apply_coupon,
    create_order,
    # The guest's own order, keyed on a token rather than a session.
    guest_order_detail,
)
from .views.guest_claim import guest_claim, guest_claim_account, guest_claim_recovery
from .views.invoice import order_credit_note, order_invoice
from .views.order import order_detail, order_list
from .views.payment import create_payment, verify_payment
from .views.refund import refund_request
from .views.returns import return_request_detail, return_requests

urlpatterns = [
    path("", order_list, name="order-list"),
    path("<int:order_id>/", order_detail, name="order-detail"),
    path("<int:order_id>/invoice/", order_invoice, name="order-invoice"),
    path("<int:order_id>/credit-note/", order_credit_note, name="order-credit-note"),
    # Mounted under the v1 store family by config/urls.py; the view owns the
    # uniform 404 for a foreign order.
    path(
        "<int:order_id>/refund-request/",
        refund_request,
        name="refund-request",
    ),
    path("checkout/", create_order, name="create-order"),
    # Lost-token recovery (#82): a one-time code mailed to the order's guest
    # inbox, then claimed to rotate the token. Both spellings mount the same
    # views; these patterns precede guest/<order_number>/ so "recovery" and
    # "claim" are never read as an order number.
    path("guest/recovery/", guest_claim_recovery, name="guest-claim-recovery"),
    path("guest/claim/", guest_claim, name="guest-claim"),
    path("guest/claim-account/", guest_claim_account, name="guest-claim-account"),
    path("guest-recovery/", guest_claim_recovery, name="guest-recovery"),
    path("guest-claim/", guest_claim, name="guest-claim-alias"),
    path("guest-claim-account/", guest_claim_account, name="guest-claim-account-alias"),
    # Guest reads take the globally unique token in the X-Guest-Order-Token
    # header, never the path or query; the number is only an extra cross-check.
    path("guest/", guest_order_detail, name="guest-order-detail"),
    path(
        "guest/<str:order_number>/",
        guest_order_detail,
        name="guest-order-detail-by-number",
    ),
    path("apply-coupon/", apply_coupon, name="apply-coupon"),
    path("payment/", create_payment, name="create-payment"),
    path("payment/verify/", verify_payment, name="verify-payment"),
    # One view for the family root: two patterns on "returns/" would leave the
    # second permanently unreachable (a listing that answers 405 forever), so
    # the view dispatches on the request method instead.
    path("returns/", return_requests, name="return-requests"),
    path(
        "returns/<int:return_request_id>/",
        return_request_detail,
        name="return-request-detail",
    ),
]
