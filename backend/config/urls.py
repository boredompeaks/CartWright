import re

from django.conf import settings
from django.contrib import admin
from django.urls import include, path, re_path
from django.views.static import serve as serve_media

from accounts.key_views import ApiKeyListView, ApiKeyRevokeView
from common.admin_search import global_search
from common.onboarding import onboarding
from common.saved_filters import delete_saved_filter, save_saved_filter
from config.schema_views import (
    CachedSchemaAPIView,
    CachedSchemaRedocView,
    CachedSchemaSwaggerUIView,
)
from ops.views import api_settings, audit_log, dashboard, health, health_detail
from orders.views.admin import (
    admin_order_cancel,
    admin_order_detail,
    admin_order_fulfill,
    admin_order_list,
)
from orders.views.refund import admin_order_refund

# The webhook authenticates no user: its only credential is the provider's
# signature over the raw request body.
from orders.webhooks import razorpay_webhook
from products.restock_views import restock_unsubscribe
from products.views import bulk_price, bulk_stock, inventory_adjust

# Issue #79: the legacy /api/ mount is gone; v1 is the only surface. The one
# kept alias is the already-emailed restock-unsubscribe link (cutover plan
# §7); every other legacy path is unmatched and returns the standard 404
# envelope.

v1_store_patterns = [
    path("products/", include("products.urls")),
    path("cart/", include("cart.urls")),
    path("orders/", include("orders.urls")),
    path("shipping/", include("shipping.urls")),
    path("config/", api_settings, name="config"),
]

v1_account_patterns = [
    path("", include("accounts.urls")),
]

v1_admin_patterns = [
    path("keys/", ApiKeyListView.as_view(), name="keys"),
    path("keys/<int:pk>/revoke/", ApiKeyRevokeView.as_view(), name="keys-revoke"),
    path("dashboard/", dashboard, name="dashboard"),
    path("audit-log/", audit_log, name="audit-log"),
    path("health/", health_detail, name="health"),
    path("orders/", admin_order_list, name="orders-list"),
    path("orders/<int:order_id>/", admin_order_detail, name="orders-detail"),
    path("orders/<int:order_id>/fulfill/", admin_order_fulfill, name="orders-fulfill"),
    path("orders/<int:order_id>/cancel/", admin_order_cancel, name="orders-cancel"),
    path("orders/<int:order_id>/refund/", admin_order_refund, name="orders-refund"),
    path(
        "inventory/adjustments/",
        inventory_adjust,
        name="inventory-adjust",
    ),
    path(
        "products/bulk-price/",
        bulk_price,
        name="products-bulk-price",
    ),
    path(
        "products/bulk-stock/",
        bulk_stock,
        name="products-bulk-stock",
    ),
]

# Named by provider so a second payment provider can be added without
# re-deciding the mount.
v1_webhook_patterns = [
    path("razorpay/", razorpay_webhook, name="razorpay-webhook"),
]

v1_urlpatterns = [
    path("store/", include((v1_store_patterns, "store"), namespace="store")),
    path("account/", include((v1_account_patterns, "account"), namespace="account")),
    path("admin/", include((v1_admin_patterns, "admin"), namespace="admin")),
    path(
        "webhooks/",
        include((v1_webhook_patterns, "webhooks"), namespace="webhooks"),
    ),
]


urlpatterns = [
    # These chrome routes must be registered BEFORE admin.site.urls, or the
    # admin URLconf swallows them.
    path("admin/dashboard/", dashboard, name="admin-dashboard"),
    path("admin/audit-log/", audit_log, name="admin-audit-log"),
    path("admin/search/", global_search, name="admin-global-search"),
    path("admin/onboarding/", onboarding, name="admin-onboarding"),
    path(
        "admin/saved-filters/<slug:app_label>/<slug:model_name>/save/",
        save_saved_filter,
        name="admin-saved-filter-save",
    ),
    path(
        "admin/saved-filters/delete/<int:pk>/",
        delete_saved_filter,
        name="admin-saved-filter-delete",
    ),
    path("admin/", include("backoffice.urls")),
    path("admin/", admin.site.urls),
    path("health/", health, name="health"),
    # Sole kept legacy alias: already-emailed unsubscribe links carry it with a
    # fragment credential. Named apart so the old unnamespaced names stay gone.
    path(
        "api/products/restock-unsubscribe/",
        restock_unsubscribe,
        name="restock-unsubscribe-legacy",
    ),
    # S10: the OpenAPI contract and its UIs, v1-only and staff-only
    # (SPECTACULAR_SETTINGS["SERVE_PERMISSIONS"]). Before the v1 include so
    # "schema/" is never offered to the store/account/admin/webhooks
    # families. url_name="schema" names the top-level route above.
    path("api/v1/schema/", CachedSchemaAPIView.as_view(), name="schema"),
    path(
        "api/v1/schema/swagger-ui/",
        CachedSchemaSwaggerUIView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
    path(
        "api/v1/schema/redoc/",
        CachedSchemaRedocView.as_view(url_name="schema"),
        name="redoc",
    ),
    path("api/v1/", include((v1_urlpatterns, "v1"), namespace="v1")),
]


# Django's static() helper returns [] when DEBUG=False, so MEDIA is routed
# explicitly; kept last so an application route is never shadowed.
urlpatterns += [
    re_path(
        r"^" + re.escape(settings.MEDIA_URL.lstrip("/")) + r"(?P<path>.*)$",
        serve_media,
        {"document_root": str(settings.MEDIA_ROOT)},
    )
]
