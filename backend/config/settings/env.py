"""Environment parsing helpers shared by every settings module."""

import json
import logging
import os
import re
import sys
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

settings_logger_name = "config.settings"
BASE_DIR = Path(__file__).resolve().parents[2]

load_dotenv()


def _host_list(raw):
    """Split a comma-separated host/origin list, tolerating padding and blanks;
    an untrimmed entry would match nothing."""
    return [entry.strip() for entry in raw.split(",") if entry.strip()]


def _env_hosts(name, default, debug):
    """Return a comma-separated host/origin list, refusing the development
    default outside development."""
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
    """Resolve an env boolean, falling back to the documented default instead of
    raising."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# Env ints never take the app down at startup: a malformed value falls back.
def _env_int(name, default):
    # Declared before the Email block, which is the first consumer.
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_positive_int(name, default):
    """Resolve an env int the consumer cannot accept zero/negative for.

    ``_env_int`` refuses a value it cannot parse; this refuses one the consumer
    cannot use (``settimeout(0)`` is non-blocking), falling back with a warning.
    """
    value = _env_int(name, default)
    if value < 1:
        logging.getLogger(settings_logger_name).warning(
            "Ignoring non-positive %s value %r; using %s", name, value, default
        )
        return default
    return value


# Importable dotted path only: a filesystem path, URL or trailing dot cannot import.
_DOTTED_PATH = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)+$")


def _env_dotted_path(name, default):
    """Resolve an importable dotted path, refusing a malformed value at boot.

    Only the shape is checked: importing an operator-supplied module at
    settings-import time is out.
    """
    raw = (os.getenv(name) or "").strip() or default
    if not _DOTTED_PATH.fullmatch(raw):
        raise ImproperlyConfigured(
            f"{name} must be an importable dotted Python path (the default is "
            f"{default}); got {raw!r}."
        )
    return raw


def _is_test_run():
    """True for a test-runner invocation; argv is the only signal available at
    settings-import time, before the runner object exists."""
    return "test" in sys.argv[1:]


def _env_dotted_path_list(name):
    """Resolve a comma-separated list of importable dotted paths, default [].

    Only the shape is checked here (see ``_env_dotted_path``): the classes are
    imported lazily by their loader and step by the boot check, never here.
    """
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
    """Resolve a JSON-object env value, falling back to {} with a warning."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        logging.getLogger(settings_logger_name).warning(
            "Ignoring unparseable %s value; using {}", name
        )
        return {}
    return value


def _env_float(name, default):
    """Resolve an env float, falling back with a warning instead of raising."""
    raw = (os.getenv(name) or "").strip() or str(default)
    try:
        return float(raw)
    except ValueError:
        logging.getLogger(settings_logger_name).warning(
            "Ignoring unparseable %s value %r; using %s", name, raw, default
        )
        return default
