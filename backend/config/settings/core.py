"""Debug flag, secret key, deployment environment and allowed hosts."""

import os
import sys

from django.core.exceptions import ImproperlyConfigured

from .env import _env_hosts, _host_list

# Fails CLOSED: an absent DJANGO_DEBUG means DEBUG=False.
DEBUG = os.getenv("DJANGO_DEBUG", "false").lower() == "true"

# "testserver" is what the test runner appends to ALLOWED_HOSTS.
THIS_MACHINE_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]", "testserver"})

_DEVELOPMENT_SECRET_KEY = "unsafe-development-key-change-me"

# Example and test values this repository has published. A value containing a
# marker is refused; a word is too short to match inside a real value.
_PUBLISHED_MARKERS = (
    "change-me",
    "unsafe-development-key",
    "not-a-real-secret",
    "label-transition-test-secret",
    "test-only-dummy",
    "fake-adapter",
    "ci-dummy",
    "concurrency-secret",
    "canary-secret",
    "q-s3-challenge-secret",
    "TESTINGONLY",
    "uat-sink-only",
    "whsec-dlh",
    "whsec_matrix_secret",
    "rzp_test_CI_DUMMY",
    "rzp_test_CONCURRENCY",
)

_PUBLISHED_WORDS = frozenset(
    {"whsec", "secret", "token-1", "rzp_test_abc", "rzp_live_abc", "rzp_live_x"}
)


def _is_published(value):
    value = value.strip().strip("\"'")
    return value in _PUBLISHED_WORDS or any(m in value for m in _PUBLISHED_MARKERS)


def _allows_weak_secrets(debug, argv):
    """A test run, or a debug boot that declares local/ci and names only this
    machine. Nothing left unset grants it."""
    if argv[1:2] == ["test"]:
        return True
    declared = (os.getenv("DJANGO_ENV") or "").strip().lower()
    hosts = _host_list(os.getenv("DJANGO_ALLOWED_HOSTS") or "localhost")
    return debug and declared in {"local", "ci"} and set(hosts) <= THIS_MACHINE_HOSTS


def _is_weak_secret_key(key):
    key = key.strip()
    return (
        len(key) < 32
        or len(set(key)) < 5
        or _is_published(key)
        or "django-insecure-" in key
    )


_WEAK_SECRETS_ALLOWED = _allows_weak_secrets(DEBUG, sys.argv)
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY") or ""

if _WEAK_SECRETS_ALLOWED:
    SECRET_KEY = SECRET_KEY or _DEVELOPMENT_SECRET_KEY
elif _is_weak_secret_key(SECRET_KEY):
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY is missing, shorter than 32 characters, or a "
        "placeholder. Set a unique key, for example the output of: "
        "openssl rand -hex 32"
    )

# The environment this deployment separates itself from; declared, validated and
# mandatory outside development.
_VALID_DEPLOY_ENVIRONMENTS = frozenset({"local", "ci", "staging", "production"})


def _deployment_environment(debug):
    """Return the declared deployment environment.

    Development may stay undeclared; every non-debug boot must name it, and an
    unknown value is refused rather than guessed at.
    """
    raw = (os.getenv("DJANGO_ENV") or "").strip().lower()
    if not raw:
        if debug:
            return "local"
        raise ImproperlyConfigured(
            "DJANGO_ENV must name the deployment environment ("
            + ", ".join(sorted(_VALID_DEPLOY_ENVIRONMENTS))
            + ") when DJANGO_DEBUG is false: an environment that cannot be "
            "named cannot be isolated from the others."
        )
    if raw not in _VALID_DEPLOY_ENVIRONMENTS:
        raise ImproperlyConfigured(
            f"Unsupported DJANGO_ENV {raw!r}; expected one of "
            + ", ".join(sorted(_VALID_DEPLOY_ENVIRONMENTS))
            + "."
        )
    return raw


DJANGO_ENV = _deployment_environment(DEBUG)

if DEBUG and DJANGO_ENV == "production":
    raise ImproperlyConfigured(
        "DJANGO_DEBUG=true with DJANGO_ENV=production would publish tracebacks "
        "and settings. Set DJANGO_DEBUG=false."
    )

ALLOWED_HOSTS = _env_hosts("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1", DEBUG)
