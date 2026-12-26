#!/usr/bin/env bash
# Release sequence for the deployable unit: pull, start db+redis, migration
# review, migrate, TOTP backfill, collectstatic, restart. Every step is
# idempotent.
#
# `manage.py migrate` below is the ONLY release-time migrate path (no Procfile
# release line, no compose migrate step): a second path always drifts.
#
# Step 3 is fail-closed: `makemigrations --check` exits non-zero when a model
# change has no committed migration, so a release can never generate one.
#
# Worker and beat are recreated BEFORE the app's `--wait` restart because
# compose replaces any container whose image id changed, and that wait gates
# on /health/, which reports degraded while the notification outbox is stale
# -- the drain must be running before the web healthcheck is judged, or a
# stale outbox would block the very release that recovers it. They are not in
# the `--wait` call because compose refuses `--wait` for a service with no
# healthcheck, and the inherited image healthcheck probes /health/, which a
# Celery container does not serve.
#
# deploy.yml runs scripts/release-uat.sh when it is executable (it is tracked
# that way); this script is the fallback and the manual release path.
#
# Knobs: RELEASE_GIT_PULL=1 also `git pull --ff-only` (off by default: the
# deploy host is already at the released commit); DB_WAIT_SECONDS (120) and
# APP_WAIT_SECONDS (180) bound the waits.

set -euo pipefail

cd "$(dirname "$0")/.."

COMPOSE_FILE=docker-compose.yml
SERVICE=backend
DB_SERVICE=db
REDIS_SERVICE=redis
# The Celery processes that must run the released image when a release ends.
# An array so each name survives `set -u` and word-splitting stays deliberate.
ASYNC_SERVICES=(worker beat)
DB_WAIT_SECONDS=${DB_WAIT_SECONDS:-120}
APP_WAIT_SECONDS=${APP_WAIT_SECONDS:-180}

log() { printf '\n=== release: %s\n' "$*"; }
fail() { printf 'release: %s\n' "$*" >&2; exit 1; }

# Fail before touching anything: compose reads the deploy secrets from .env
# and would otherwise report each missing variable one line at a time.
[ -f "$COMPOSE_FILE" ] || fail "$COMPOSE_FILE not found (run this from the repository)."
[ -f .env ] || fail \
  'no .env at the repository root - it carries the deploy secrets (see the env contract at the top of docker-compose.yml). It is git-ignored and must never be committed.'

compose() { docker compose -f "$COMPOSE_FILE" "$@"; }

# One-shot management command on the released image, in the project network,
# so it talks to the same code and the same database the app serves.
# PGOPTIONS is forwarded: settings appends it to the connection options, so a
# caller can lift the session caps for one command.
manage() { compose run --rm -T -e PGOPTIONS "$SERVICE" python manage.py "$@"; }

if [ "${RELEASE_GIT_PULL:-0}" = "1" ]; then
  log 'pull: fast-forward the checkout'
  git pull --ff-only
fi

log 'pull: build the released image and refresh the database and redis images'
compose build --pull "$SERVICE"
compose pull --quiet "$DB_SERVICE"
compose pull --quiet "$REDIS_SERVICE"

# Migrations run against the live database, so `--wait` blocks on the db
# healthcheck instead of racing it; redis comes up in the same step because
# step 6 starts worker and beat against it.
log 'database and broker: start and wait until both accept connections'
compose up -d --wait --wait-timeout "$DB_WAIT_SECONDS" "$DB_SERVICE" "$REDIS_SERVICE"

# Checked on its own: makemigrations runs the same checks, and their failure
# must not be reported as a missing migration.
log 'review: Django settings and system checks'
if ! manage check; then
  fail 'Django settings or system checks failed (see the errors above): fix the named keys in .env and re-run. Nothing was migrated.'
fi

log 'review: refuse to release when model changes are missing their migration'
if ! manage makemigrations --check --dry-run; then
  fail 'migration review failed (see the output above). For model changes without committed migrations: run `manage.py makemigrations`, commit the generated files under backend/*/migrations/, and re-run. R-22.11 requires migrations to be reviewed and present before release.'
fi

log 'migrate: apply migrations'
# task: #121 delta3 - emitted so the pause is seen at migrate time, not buried in a comment.
log 'WARNING (#121): PAUSE catalogue/variant-admin writes NOW - migrate is about to run (old backend still serving). Rerun-safe/idempotent.'
log 'WARNING (#121): a variant created mid-run can leave an extra Default variant - delete the unintended Default afterwards.'
# Index/backfill migrations outlive the request statement caps; lift the
# session timeouts for this one command (PGOPTIONS is appended after the
# defaults, so it wins them, but a timeout the DATABASE_URL itself names keeps
# the URL value - do not pin caps in the URL if migrate must outlive them).
# Table-lock waits stay short whatever is set here: migrate retries them and
# exits non-zero if it cannot get through (common/lock_safe_migrate.py).
export PGOPTIONS='-c statement_timeout=0 -c lock_timeout=0 -c idle_in_transaction_session_timeout=0'
manage migrate --noinput
unset PGOPTIONS

# #122 C2 (S1): encrypt any legacy plaintext TOTP secrets migrate alone can
# leave readable (old-writer window / restored DB). The backfill is
# idempotent, skips rows already encrypted under the configured key, and
# aborts on a foreign-key token. Plain call under `set -euo pipefail` - no
# swallowing - so a failure stops the release before collectstatic/restart
# rather than serving with plaintext secrets still at rest.
log 'totp-backfill: encrypt legacy plaintext TOTP secrets'
manage backfill_totp_encryption

# The image already collected at build time; this refreshes what the released
# code changed, and whitenoise serves STATIC_ROOT.
log 'assets: collectstatic'
manage collectstatic --noinput

# Worker and beat are recreated in their own plain `up` BEFORE the app
# restart below, so both land on the image built in step 1 and the drain is
# already running when /health/ is judged. They are deliberately absent from
# the `--wait` call: the inherited healthcheck probes gunicorn's /health/,
# which a Celery container does not serve, and compose refuses `--wait` for a
# service with no healthcheck. A real replacement probe does not exist for
# beat, so the release gates on the app's /health/ and `compose ps` shows
# the rest.
log 'restart: recreate worker and beat on the released image'
compose up -d "${ASYNC_SERVICES[@]}"

# Recreating the container IS the gunicorn restart (the image CMD is
# `exec gunicorn ...`, so PID 1 is gunicorn); `--wait` blocks until /health/
# answers 200, so the release is only reported finished once the app serves.
log 'restart: run the app on the released image and wait for /health/'
compose up -d --wait --wait-timeout "$APP_WAIT_SECONDS" --remove-orphans "$SERVICE"
compose ps