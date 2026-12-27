from django.urls import path

from . import views, views_live

app_name = "backoffice"

urlpatterns = [
    path("preferences/", views.preferences, name="preferences"),
    path("wizard/", views.wizard, name="wizard"),
    path(
        "preferences/tooltip-dismissed/",
        views.tooltip_dismiss,
        name="tooltip_dismiss",
    ),
    path("live/revision/", views_live.revision, name="live_revision"),
]
