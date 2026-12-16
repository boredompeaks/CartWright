"""Refresh the INR conversion rates used by entitlement metering.

Source contract (JSON over HTTP; URL from ``--url`` or
``CURRENCY_RATE_SOURCE_URL``)::

    {"base": "INR",
     "as_of": "2026-12-16T00:00:00Z",
     "rates": {"USD": 83.25, "EUR": 90.10}}

``base`` must be INR and ``rates[c]`` is INR per ONE major unit of ``c``.
Every row is written with the source timestamp (``as_of``) and the source URL,
so metering can prove a rate is live and refuse a stale one. The whole
response is validated before the first write: a malformed payload, a
non-positive rate or an unreachable source raises CommandError and leaves the
stored rates untouched (no partial refresh).
"""

from datetime import UTC
from decimal import Decimal, InvalidOperation

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ops.models import CurrencyRate

MAX_SOURCE_LENGTH = 128


class Command(BaseCommand):
    help = "Refresh INR conversion rates used by entitlement metering."

    def add_arguments(self, parser):
        parser.add_argument(
            "--url",
            default="",
            help="Rate source URL (defaults to settings.CURRENCY_RATE_SOURCE_URL).",
        )
        parser.add_argument("--timeout", type=float, default=10.0)

    def handle(self, *args, **options):
        url = options["url"] or getattr(settings, "CURRENCY_RATE_SOURCE_URL", "")
        if not url:
            raise CommandError("CURRENCY_RATE_SOURCE_URL is not configured")
        try:
            response = requests.get(url, timeout=options["timeout"])
            response.raise_for_status()
            data = response.json()
        except Exception as exc:
            raise CommandError(f"rate source unreachable: {exc}") from exc
        written = self._write_rates(data, source=url)
        self.stdout.write(
            self.style.SUCCESS(f"refreshed {written} currency rate(s) from {url}")
        )

    def _parse(self, data):
        """Validate the whole payload: (as_of, {code: Decimal}) or CommandError."""
        if not isinstance(data, dict) or data.get("base") != "INR":
            raise CommandError("rate source must quote base INR")
        as_of = parse_datetime(str(data.get("as_of") or ""))
        if as_of is None:
            raise CommandError("rate source is missing an ISO-8601 as_of timestamp")
        if timezone.is_naive(as_of):
            as_of = timezone.make_aware(as_of, UTC)
        rates = data.get("rates")
        if not isinstance(rates, dict) or not rates:
            raise CommandError("rate source is missing rates")
        parsed = {}
        for raw_code, raw_value in rates.items():
            code = str(raw_code).upper()
            if len(code) != 3 or not code.isalpha():
                raise CommandError(f"invalid currency code {raw_code!r}")
            try:
                value = Decimal(str(raw_value))
            except InvalidOperation as exc:
                raise CommandError(f"invalid rate for {code}: {raw_value!r}") from exc
            if not value.is_finite() or value <= 0:
                raise CommandError(f"non-positive rate for {code}: {raw_value!r}")
            if code != "INR":
                parsed[code] = value
        return as_of, parsed

    def _write_rates(self, data, *, source):
        as_of, parsed = self._parse(data)
        for code, value in parsed.items():
            CurrencyRate.objects.update_or_create(
                currency=code,
                defaults={
                    "rate_to_inr": value,
                    "as_of": as_of,
                    "source": source[:MAX_SOURCE_LENGTH],
                },
            )
        return len(parsed)
