"""App config for the project package.

Deliberately separate from ``config.admin``: that module imports the admin
login form, which touches Django models, so it may only load once the app
registry is ready. Django imports this module in phase 1; ``AdminConfig.ready``
resolves ``default_site`` later.
"""

from django.contrib.admin.apps import AdminConfig


class MFAAdminConfig(AdminConfig):
    default_site = "config.admin.MFAAdminSite"
