from django.conf import settings


def default_currency():
    """Store-config-driven currency for new money-bearing rows.

    A callable default so a deployment can retune DEFAULT_CURRENCY without a
    code change; the 0008 backfill stamps existing rows with 'INR', so
    migrations stay deterministic.
    """
    return settings.DEFAULT_CURRENCY


# Migrations record this by its public path, not by the module it sits in.
default_currency.__module__ = "orders.models"
