"""Environment parsing helpers shared by every settings module."""

import json
import logging
import os
import re
import sys
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

SETTINGS_LOGGER = "config.settings"
# The backend/ directory.
BASE_DIR = Path(__file__).resolve().parents[2]

load_dotenv()


def _host_list(raw):
    return [entry.strip() for entry in raw.split(",") if entry.strip()]


def _env_hosts(name, default, debug):
    """Comma-separated hosts or origins; the default is refused when DEBUG is off."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        if not debug:
            raise ImproperlyConfigured(
                f"{name} must be set explicitly when DJANGO_DEBUG is false "
                f"(comma-separated); the development default {default!r} is "
                f"never a deployed environment's configuration."
            )
        raw = default
    return _host_list(raw)


def _env_bool(name, default):
    """Unset gives the default; anything but 1/true/yes/on is False."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_positive_int(name, default):
    """Like _env_int, but also falls back on zero or a negative value."""
    value = _env_int(name, default)
    if value < 1:
        logging.getLogger(SETTINGS_LOGGER).warning(
            "Ignoring non-positive %s value %r; using %s", name, value, default
        )
        return default
    return value


_DOTTED_PATH = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)+$")


def _env_dotted_path(name, default):
    """A dotted import path; only its shape is checked, nothing is imported."""
    raw = (os.getenv(name) or "").strip() or default
    if not _DOTTED_PATH.fullmatch(raw):
        raise ImproperlyConfigured(
            f"{name} must be an importable dotted Python path (the default is "
            f"{default}); got {raw!r}."
        )
    return raw


def _is_test_run():
    """argv is the only signal available while settings are imported."""
    return "test" in sys.argv[1:]


def _env_dotted_path_list(name):
    """Comma-separated dotted paths; only their shape is checked."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return []
    paths = [entry.strip() for entry in raw.split(",") if entry.strip()]
    for path in paths:
        if not _DOTTED_PATH.fullmatch(path):
            raise ImproperlyConfigured(
                f"{name} entries must be importable dotted Python paths; got {path!r}."
            )
    return paths


def _env_json_dict(name):
    """A JSON object, or {} with a warning."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        logging.getLogger(SETTINGS_LOGGER).warning(
            "Ignoring unparseable %s value; using {}", name
        )
        return {}
    return value


def _env_float(name, default):
    """A float, or the default with a warning."""
    raw = (os.getenv(name) or "").strip() or str(default)
    try:
        return float(raw)
    except ValueError:
        logging.getLogger(SETTINGS_LOGGER).warning(
            "Ignoring unparseable %s value %r; using %s", name, raw, default
        )
        return default
