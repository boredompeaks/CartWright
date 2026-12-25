#!/bin/sh
# Shared web startup for the backend/Dockerfile CMD and the Procfile web
# line, so both entrypoints validate identically before gunicorn binds.
# task: PR285-devin - 0 workers binds without ever serving and 0 threads
# fail worker boot, so non-positive GUNICORN_WORKERS/GUNICORN_THREADS are
# refused here. Unset or empty sizes from the connection budget
# (common/connection_budget.py), 2 x 6 if that cannot run.
# PR285-devin-delta1: parse with Python int() semantics (the parser
# gunicorn itself uses) so previously accepted forms - surrounding
# whitespace, an optional sign, underscores between digits - keep working
# and are normalized to canonical decimal; only unparseable or <= 0
# values are refused, by setting name.
set -eu

command -v python3 >/dev/null 2>&1 || {
    echo "ERROR: python3 is required to validate GUNICORN_WORKERS/GUNICORN_THREADS" >&2
    exit 1
}

auto=$(python3 -m common.connection_budget) || auto="2 6"
workers=${GUNICORN_WORKERS:-${auto% *}}
threads=${GUNICORN_THREADS:-${auto#* }}

positive_int() {
    normalized=$(python3 -c '
import sys
try:
    value = int(sys.argv[2])
    if value <= 0:
        raise ValueError
except ValueError:
    print(f"ERROR: {sys.argv[1]} must be a positive integer, got {sys.argv[2]!r}", file=sys.stderr)
    sys.exit(1)
print(value)
' "$1" "$2") || exit 1
    printf %s "$normalized"
}

workers=$(positive_int GUNICORN_WORKERS "$workers")
threads=$(positive_int GUNICORN_THREADS "$threads")
# Settings read these (admission caps follow the thread count).
export GUNICORN_WORKERS="$workers" GUNICORN_THREADS="$threads"

# Crash-stop bounds, not a request deadline: liveness kill, bounded
# shutdown, and jittered request-count recycling to shed slow leaks.
exec gunicorn config.wsgi:application --bind "0.0.0.0:${PORT:-8000}" \
    --config python:config.gunicorn_conf \
    --workers "$workers" --worker-class gthread --threads "$threads" \
    --timeout 30 --graceful-timeout 25 \
    --max-requests 2000 --max-requests-jitter 200 \
    --access-logfile - --error-logfile -
