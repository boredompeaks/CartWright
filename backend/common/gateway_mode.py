"""Whether this install's payment gateway keys are live or test ones."""

from django.conf import settings


def razorpay_mode() -> str:
    key = getattr(settings, "RAZORPAY_KEY_ID", "") or ""
    if key.startswith("rzp_test_"):
        return "test"
    if key.startswith("rzp_live_"):
        return "live"
    return "unset"


def install_mode() -> str:
    """Live only beside live gateway keys. Staff API keys carry this mode."""
    return "live" if razorpay_mode() == "live" else "test"
