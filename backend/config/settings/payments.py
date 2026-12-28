"""Payment provider and the capture and refund recovery knobs."""

import os

from .env import _env_bool, _env_dotted_path, _env_positive_int

RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET")

# Separate from the API key pair; the webhook answers 503 while it is unset.
RAZORPAY_WEBHOOK_SECRET = (os.getenv("RAZORPAY_WEBHOOK_SECRET") or "").strip()

# A stalled refund blocks every other refund for that order.
RAZORPAY_TIMEOUT = _env_positive_int("RAZORPAY_TIMEOUT", 10)
PAYMENT_EVENT_RETENTION_DAYS = _env_positive_int("PAYMENT_EVENT_RETENTION_DAYS", 30)

# Off means alert only.
PAYMENT_HELD_CAPTURE_AUTO_REFUND = _env_bool("PAYMENT_HELD_CAPTURE_AUTO_REFUND", False)

RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS = _env_positive_int(
    "RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS", 900
)

# Younger orders are still being handled by verify and the webhook.
STRAND_HEAL_MIN_AGE_SECONDS = _env_positive_int("STRAND_HEAL_MIN_AGE_SECONDS", 300)

# Past this age the provider is no longer probed.
STRAND_HEAL_MAX_AGE_SECONDS = _env_positive_int("STRAND_HEAL_MAX_AGE_SECONDS", 604800)
STRAND_HEAL_SCAN_BATCH = _env_positive_int("STRAND_HEAL_SCAN_BATCH", 500)

# Hard bound on gateway reads per pass.
STRAND_HEAL_PROBE_BATCH = _env_positive_int("STRAND_HEAL_PROBE_BATCH", 25)

STRAND_HEAL_PROBE_COOLDOWN_SECONDS = _env_positive_int(
    "STRAND_HEAL_PROBE_COOLDOWN_SECONDS", 3600
)

STRAND_HEAL_MAX_PAYMENTS_PER_ORDER = _env_positive_int(
    "STRAND_HEAL_MAX_PAYMENTS_PER_ORDER", 3
)

# Only the shape is checked here; orders.checks imports and verifies it.
PAYMENT_PROVIDER_ADAPTER = _env_dotted_path(
    "PAYMENT_PROVIDER_ADAPTER", "orders.provider.RazorpayAdapter"
)
