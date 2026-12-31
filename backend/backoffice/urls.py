from django.urls import path

from . import api_key_views, views, views_live

app_name = "backoffice"

urlpatterns = [
    path("preferences/", views.preferences, name="preferences"),
    path("api-keys/", api_key_views.api_keys, name="api_keys"),
    path(
        "api-keys/<int:pk>/revoke/",
        api_key_views.api_key_revoke,
        name="api_key_revoke",
    ),
    path("preferences/theme/", views.theme, name="theme"),
    path("wizard/", views.wizard, name="wizard"),
    path("setup/dismiss/", views.setup_dismiss, name="setup_dismiss"),
    path(
        "preferences/tooltip-dismissed/",
        views.tooltip_dismiss,
        name="tooltip_dismiss",
    ),
    path("live/revision/", views_live.revision, name="live_revision"),
]
