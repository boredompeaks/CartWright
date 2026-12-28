from django.conf import settings


def default_currency():
    """Currency for new money rows; callable so DEFAULT_CURRENCY can be retuned."""
    return settings.DEFAULT_CURRENCY
