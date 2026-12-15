#!/bin/sh
# Shared web startup for the backend/Dockerfile CMD and the Procfile web
# line, so both entrypoints validate identically before gunicorn binds.
# task: PR285-devin - 0 workers binds without ever serving and 0 threads
# fail worker boot, so non-positive GUNICORN_WORKERS/GUNICORN_THREADS are
# refused here. Unset or empty keeps the documented defaults (3 x 4).
set -eu

workers=${GUNICORN_WORKERS:-3}
threads=${GUNICORN_THREADS:-4}

positive_int() {
    case $2 in
        ''|*[!0-9]*)
            echo "ERROR: $1 must be a positive integer, got '$2'" >&2
            exit 1
            ;;
    esac
    if [ "$2" -eq 0 ]; then
        echo "ERROR: $1 must be a positive integer, got '$2'" >&2
        exit 1
    fi
}

positive_int GUNICORN_WORKERS "$workers"
positive_int GUNICORN_THREADS "$threads"

exec gunicorn config.wsgi:application --bind "0.0.0.0:${PORT:-8000}" \
    --workers "$workers" --worker-class gthread --threads "$threads" \
    --access-logfile - --error-logfile -
