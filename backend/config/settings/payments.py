"""Payment provider and the capture and refund recovery knobs."""

import os

from .env import _env_bool, _env_dotted_path, _env_positive_int

RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET")

# Razorpay signs webhooks with this secret, a different credential from the key
# pair above; the endpoint fails closed (503) while it is unset.
RAZORPAY_WEBHOOK_SECRET = (os.getenv("RAZORPAY_WEBHOOK_SECRET") or "").strip()

# Same bounded-failure argument for the gateway: a stalled refund parks every
# other refund for the order behind its lock. The SDK takes it as a per-request
# kwarg, because a constructor timeout would be discarded.
RAZORPAY_TIMEOUT = _env_positive_int("RAZORPAY_TIMEOUT", 10)

# Layer-D money-path sweeps (#86/#115 residuals, alert-only) are anchored
# to wall-clock crontabs (below), reusing the daily purge precedent: an
# interval entry installed at beat_init would restart its timer on every
# beat recreation, so frequent releases could postpone a daily sweep
# indefinitely, while a crontab always fires at its next wall-clock slot.
# Reconciliation is hourly at :11 (its 24h default window covers a missed
# tick); the sweep/purge are daily at CELERY_BEAT_PURGE_HOUR.
# Retention passed to purge_payment_events by its beat task (the command
# itself takes --days with no default, so scheduling must name a window).
PAYMENT_EVENT_RETENTION_DAYS = _env_positive_int("PAYMENT_EVENT_RETENTION_DAYS", 30)

# Held-capture auto-refund writer (#86): OFF by default (alert-only); ON is
# the owner's separate activation call, not this setting's problem to make.
PAYMENT_HELD_CAPTURE_AUTO_REFUND = _env_bool("PAYMENT_HELD_CAPTURE_AUTO_REFUND", False)

# A recorded capture undrained past this age alerts: the drain ticks every
# minute, so 900s is fifteen missed ticks, not one maintenance pause.
RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS = _env_positive_int(
    "RECORDED_CAPTURE_BACKLOG_ALERT_SECONDS", 900
)

# A just-paid order is still being handled by verify/webhook: judge nothing
# inside the reservation window's first minutes.
STRAND_HEAL_MIN_AGE_SECONDS = _env_positive_int("STRAND_HEAL_MIN_AGE_SECONDS", 300)

# Past this age the local-evidence path still heals, but the provider probe
# stops: reconcile_payments and an operator own older divergences.
STRAND_HEAL_MAX_AGE_SECONDS = _env_positive_int("STRAND_HEAL_MAX_AGE_SECONDS", 604800)

# Orders examined per pass (local evidence is then read per order).
STRAND_HEAL_SCAN_BATCH = _env_positive_int("STRAND_HEAL_SCAN_BATCH", 500)

# Gateway reads per pass: the hard bound on provider cost, shared by the
# order probe and every local-evidence path that confirms a payment.
STRAND_HEAL_PROBE_BATCH = _env_positive_int("STRAND_HEAL_PROBE_BATCH", 25)

# One gateway read per order per window; without it an abandoned payment page
# would be re-read on every tick.
STRAND_HEAL_PROBE_COOLDOWN_SECONDS = _env_positive_int(
    "STRAND_HEAL_PROBE_COOLDOWN_SECONDS", 3600
)

# One order can legitimately have several payment attempts; only this many
# captured ones are driven per pass.
STRAND_HEAL_MAX_PAYMENTS_PER_ORDER = _env_positive_int(
    "STRAND_HEAL_MAX_PAYMENTS_PER_ORDER", 3
)

# The payment provider adapter (orders.provider.ProviderAdapter). Only the
# shape is resolved here; the class itself is imported lazily by
# orders.provider.get_provider_adapter, never at settings import, and the
# orders boot check (orders.checks) proves it resolves and conforms before
# any money moves.
PAYMENT_PROVIDER_ADAPTER = _env_dotted_path(
    "PAYMENT_PROVIDER_ADAPTER", "orders.provider.RazorpayAdapter"
)
