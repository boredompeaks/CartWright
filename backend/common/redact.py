"""Finding staff API keys in text that is about to leave the process."""

import re

# The visible prefix (eight characters after the marker) stays readable.
_API_KEY = re.compile(r"cw(?:k|_live|_test)_[A-Za-z0-9_-]{9,}")


def redact_api_keys(text: str) -> str:
    return _API_KEY.sub("[api key]", text)
