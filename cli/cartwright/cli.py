"""Thin launcher for the Cartwright commerce core container.

The container image is the product; this CLI only builds the docker commands,
so it has no third-party dependencies and cannot drift from the core's Python
version.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

from . import __version__

DEFAULT_REGISTRY = "ghcr.io/boredompeaks"
# PR201-delta1: ghcr-publish/release compute ghcr.io/<repo>-backend; repo is perfume-store-backend.
DEFAULT_IMAGE_NAME = "perfume-store-backend-backend"
DEFAULT_COMPOSE = "docker-compose.yml"
DEFAULT_VERSION = "latest"


def image_ref(*, image=None, version=None, registry=None, name=None):
    """Return the image reference, with explicit arguments beating env vars."""
    if image:
        return image
    registry = registry or os.environ.get("CARTWRIGHT_REGISTRY", DEFAULT_REGISTRY)
    name = name or os.environ.get("CARTWRIGHT_IMAGE_NAME", DEFAULT_IMAGE_NAME)
    version = version or os.environ.get("CARTWRIGHT_VERSION", DEFAULT_VERSION)
    return f"{registry}/{name}:{version}"


def _run(cmd, env=None):
    print("+ " + " ".join(cmd), file=sys.stderr)
    try:
        return subprocess.run(cmd, env=env, check=False).returncode
    except FileNotFoundError:
        print("cartwright: docker is not installed or not on PATH", file=sys.stderr)
        return 127


def _compose(action, *, compose, services=(), env=None):
    cmd = ["docker", "compose", "-f", compose, *action, *services]
    return _run(cmd, env=env)


def _compose_env(image):
    return {**os.environ, "CARTWRIGHT_IMAGE": image}


_FRESH_DB_PROBE = (
    "from django.db import connection; "
    "print('CARTWRIGHT_DB_FRESH' if not connection.introspection.table_names() "
    "else 'CARTWRIGHT_DB_EXISTING')"
)


def _capture(cmd, env=None):
    print("+ " + " ".join(cmd), file=sys.stderr)
    try:
        result = subprocess.run(
            cmd, env=env, check=False, capture_output=True, text=True
        )
    except FileNotFoundError:
        print("cartwright: docker is not installed or not on PATH", file=sys.stderr)
        return 127, ""
    stdout = result.stdout if isinstance(result.stdout, str) else ""
    return result.returncode, stdout


def _compose_services(compose, env=None):
    # PR201-delta3: validate names before migrate/up, so a typo migrates nothing.
    rc, out = _capture(
        ["docker", "compose", "-f", compose, "config", "--services"], env=env
    )
    return rc, [line.strip() for line in out.splitlines() if line.strip()]


def _database_is_fresh(compose, env=None):
    # PR201-delta3: only a table-less DB is provably fresh; anything else is not.
    cmd = ["docker", "compose", "-f", compose, "run", "--rm", "backend"]
    cmd += ["python", "manage.py", "shell", "-c", _FRESH_DB_PROBE]
    rc, out = _capture(cmd, env=env)
    if rc != 0:
        return None
    if "CARTWRIGHT_DB_FRESH" in out:
        return True
    if "CARTWRIGHT_DB_EXISTING" in out:
        return False
    return None


def build_parser():
    parser = argparse.ArgumentParser(
        prog="cartwright", description="Run the Cartwright commerce core."
    )
    parser.add_argument(
        "--version", action="version", version=f"cartwright {__version__}"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("image", help="print the image reference")
    p.add_argument("--image", help="full image reference (wins over --tag)")
    p.add_argument("--tag", dest="version", help="image tag, e.g. v0.1.0")

    p = sub.add_parser("pull", help="pull the image")
    p.add_argument("--image")
    p.add_argument("--tag", dest="version")

    p = sub.add_parser("up", help="start the stack")
    p.add_argument(
        "--compose", default=os.environ.get("CARTWRIGHT_COMPOSE", DEFAULT_COMPOSE)
    )
    p.add_argument("--image")
    p.add_argument("--tag", dest="version")
    p.add_argument(
        "--migrate",
        action="store_true",
        help="migrate before up; pause capture writers first",
    )
    p.add_argument("services", nargs="*", help="optional compose services")

    p = sub.add_parser("down", help="stop the stack")
    p.add_argument(
        "--compose", default=os.environ.get("CARTWRIGHT_COMPOSE", DEFAULT_COMPOSE)
    )

    p = sub.add_parser("ps", help="show stack status")
    p.add_argument(
        "--compose", default=os.environ.get("CARTWRIGHT_COMPOSE", DEFAULT_COMPOSE)
    )

    p = sub.add_parser("logs", help="follow stack logs")
    p.add_argument(
        "--compose", default=os.environ.get("CARTWRIGHT_COMPOSE", DEFAULT_COMPOSE)
    )
    p.add_argument("services", nargs="*", help="optional compose services")

    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    if args.command == "image":
        print(image_ref(image=args.image, version=args.version))
        return 0

    if args.command == "pull":
        return _run(
            ["docker", "pull", image_ref(image=args.image, version=args.version)]
        )

    if args.command == "up":
        image = image_ref(image=args.image, version=args.version)
        env = _compose_env(image)
        # PR201-delta3: validate services first; a typo must not migrate then fail.
        if args.services:
            rc, known = _compose_services(args.compose, env=env)
            if rc != 0:
                print(
                    "cartwright: could not list compose services; backend not started",
                    file=sys.stderr,
                )
                return rc
            unknown = [s for s in args.services if s not in known]
            if unknown:
                print(
                    "cartwright: unknown compose service(s): "
                    f"{', '.join(unknown)}; backend not started",
                    file=sys.stderr,
                )
                return 2
        # PR201-delta3: auto-migrate a provably fresh DB; existing DB needs --migrate.
        wants_backend = not args.services or "backend" in args.services
        migrate = args.migrate
        if args.migrate:
            print(
                "cartwright: Pause capture writers before migrating.",
                file=sys.stderr,
            )
        elif wants_backend:
            fresh = _database_is_fresh(args.compose, env=env)
            if fresh:
                migrate = True
            elif fresh is False:
                print(
                    "cartwright: existing database detected; skipping "
                    "auto-migrate. Pause capture writers and re-run "
                    "with --migrate.",
                    file=sys.stderr,
                )
            else:
                print(
                    "cartwright: could not verify database is fresh; "
                    "skipping auto-migrate. Pause capture writers and "
                    "re-run with --migrate.",
                    file=sys.stderr,
                )
        if migrate:
            rc = _compose(
                ["run", "--rm", "backend", "python", "manage.py", "migrate"],
                compose=args.compose,
                env=env,
            )
            if rc != 0:
                print(
                    "cartwright: database migration failed; backend not started",
                    file=sys.stderr,
                )
                return rc
        return _compose(
            ["up", "-d"],
            compose=args.compose,
            services=args.services,
            env=env,
        )

    if args.command == "down":
        return _compose(["down"], compose=args.compose)

    if args.command == "ps":
        return _compose(["ps"], compose=args.compose)

    if args.command == "logs":
        return _compose(
            ["logs", "-f"], compose=args.compose, services=args.services
        )

    return 2
