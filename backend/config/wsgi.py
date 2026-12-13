import os

from django.core.exceptions import ImproperlyConfigured
from django.core.wsgi import get_wsgi_application

from orders.checks import _provider_adapter_check, format_boot_errors
from shipping.checks import _shipping_adapter_check

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

application = get_wsgi_application()

# Preflight (P5's second half): Django runs system checks on management
# commands, not on a direct WSGI boot, so a bogus PAYMENT_PROVIDER_ADAPTER
# would otherwise serve traffic and only fail mid-checkout. Refuse to boot
# here instead, with the same orders.E001/E002/E003 errors `manage.py
# check` reports.
# task: PR212-delta1 -- shipping.E001/E002 get the same refusal, so a bogus
# SHIPPING_PROVIDER_ADAPTERS entry cannot boot either.
_errors = [
    error
    for error in _provider_adapter_check(app_configs=None)
    if not error.is_silenced()
] + [
    error
    for error in _shipping_adapter_check(app_configs=None)
    if not error.is_silenced()
]
if _errors:
    raise ImproperlyConfigured(format_boot_errors(_errors))
