"""Whether this install's payment gateway keys are live or test ones."""

from django.conf import settings


def razorpay_mode() -> str:
    key = getattr(settings, "RAZORPAY_KEY_ID", "") or ""
    if key.startswith("rzp_test_"):
        return "test"
    if key.startswith("rzp_live_"):
        return "live"
    return "unset"


def api_key_mode() -> str:
    """The mode of staff API keys here: live only beside a live gateway."""
    return "live" if razorpay_mode() == "live" else "test"
