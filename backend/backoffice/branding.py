"""Dynamic admin branding from the store's SiteSettings singleton."""

from django.conf import settings

from ops.models import SiteSettings


def admin_branding() -> dict:
    """Branding context for every admin page; reads the singleton without writing it."""
    name = (
        SiteSettings.objects.filter(pk=1).values_list("name", flat=True).first() or ""
    ).strip()
    if name:
        site_header = f"{name} — store admin"
        site_title = f"{name} admin"
    else:
        site_header = "Store admin"
        site_title = "Store admin"
    return {
        "site_header": site_header,
        "site_title": site_title,
        "index_title": "Store operations",
        "site_url": settings.STOREFRONT_URL or "",
    }
