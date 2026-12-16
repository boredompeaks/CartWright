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

import json
from datetime import UTC
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ops.currency import rate_timestamp_problem
from ops.models import CurrencyRate

MAX_SOURCE_LENGTH = 128
# CurrencyRate.rate_to_inr is max_digits=20, decimal_places=10: ten integer
# digits is the storage bound PostgreSQL enforces with a DataError.
MAX_RATE_INTEGER_DIGITS = 10
# The whole rate source is a handful of quotes; a body beyond this is not a
# payload we would accept anyway, and reading it whole would be an unbounded
# allocation driven by a remote server.
MAX_RATE_SOURCE_BYTES = 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024


class Command(BaseCommand):
    help = "Refresh INR conversion rates used by entitlement metering."

    def add_arguments(self, parser):
        parser.add_argument(
            "--url",
            default="",
            help="Rate source URL (defaults to settings.CURRENCY_RATE_SOURCE_URL).",
        )
        parser.add_argument("--timeout", type=float, default=10.0)

    @staticmethod
    def _checked_url(url):
        """Refuse a cleartext remote feed: an on-path party could rewrite rates.

        Loopback stays allowed so a local development feed keeps working.
        """
        parsed = urlparse(url)
        if parsed.scheme == "https":
            return url
        if parsed.scheme == "http" and parsed.hostname in (
            "127.0.0.1",
            "localhost",
            "::1",
        ):
            return url
        raise CommandError(f"rate source must be https (or loopback http), got: {url}")

    def _fetch(self, url, timeout):
        """The source JSON, streamed and refused past MAX_RATE_SOURCE_BYTES."""
        url = self._checked_url(url)
        try:
            response = requests.get(url, timeout=timeout, stream=True)
        except Exception as exc:
            raise CommandError(f"rate source unreachable: {exc}") from exc
        try:
            response.raise_for_status()
            chunks = []
            total = 0
            for chunk in response.iter_content(chunk_size=_READ_CHUNK_BYTES):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_RATE_SOURCE_BYTES:
                    raise CommandError(
                        f"rate source response exceeds {MAX_RATE_SOURCE_BYTES} bytes"
                    )
                chunks.append(chunk)
            return json.loads(b"".join(chunks))
        except CommandError:
            raise
        except Exception as exc:
            raise CommandError(f"rate source unreachable: {exc}") from exc
        finally:
            close = getattr(response, "close", None)
            if close is not None:
                close()

    def handle(self, *args, **options):
        url = options["url"] or getattr(settings, "CURRENCY_RATE_SOURCE_URL", "")
        if not url:
            raise CommandError("CURRENCY_RATE_SOURCE_URL is not configured")
        data = self._fetch(url, options["timeout"])
        written = self._write_rates(data, source=url)
        self.stdout.write(
            self.style.SUCCESS(f"refreshed {written} currency rate(s) from {url}")
        )

    def _parse_rate(self, raw_code, raw_value):
        """One (code, value) pair, validated against the column's bounds."""
        code = str(raw_code).upper()
        if len(code) != 3 or not code.isalpha():
            raise CommandError(f"invalid currency code {raw_code!r}")
        try:
            value = Decimal(str(raw_value))
        except InvalidOperation as exc:
            raise CommandError(f"invalid rate for {code}: {raw_value!r}") from exc
        if not value.is_finite() or value <= 0:
            raise CommandError(f"non-positive rate for {code}: {raw_value!r}")
        if value >= Decimal(10) ** MAX_RATE_INTEGER_DIGITS:
            # Rejected here, before any write: the column would raise a
            # DataError halfway through the refresh.
            raise CommandError(f"rate for {code} is too large to store: {value}")
        return code, value

    def _parse_as_of(self, data):
        """The source timestamp: aware, and inside the metering window."""
        as_of = parse_datetime(str(data.get("as_of") or ""))
        if as_of is None:
            raise CommandError("rate source is missing an ISO-8601 as_of timestamp")
        if timezone.is_naive(as_of):
            as_of = timezone.make_aware(as_of, UTC)
        problem = rate_timestamp_problem(as_of)
        if problem:
            # The reader would refuse this quote, so storing it would disable
            # metering for the currency instead of refreshing it.
            raise CommandError(f"rate source timestamp is unusable: {problem}")
        return as_of

    def _parse(self, data):
        """Validate the whole payload: (as_of, {code: Decimal}) or CommandError."""
        if not isinstance(data, dict) or data.get("base") != "INR":
            raise CommandError("rate source must quote base INR")
        as_of = self._parse_as_of(data)
        rates = data.get("rates")
        if not isinstance(rates, dict) or not rates:
            raise CommandError("rate source is missing rates")
        parsed = {}
        for raw_code, raw_value in rates.items():
            code, value = self._parse_rate(raw_code, raw_value)
            if code != "INR":
                parsed[code] = value
        return as_of, parsed

    def _write_rates(self, data, *, source):
        as_of, parsed = self._parse(data)
        try:
            # One transaction for the whole refresh: a failure on any row
            # rolls back the rows already written, so metering never sees a
            # mix of old and new quotes from a failed refresh.
            with transaction.atomic():
                for code, value in parsed.items():
                    CurrencyRate.objects.update_or_create(
                        currency=code,
                        defaults={
                            "rate_to_inr": value,
                            "as_of": as_of,
                            "source": source[:MAX_SOURCE_LENGTH],
                        },
                    )
        except DatabaseError as exc:
            raise CommandError(f"could not store currency rates: {exc}") from exc
        return len(parsed)
