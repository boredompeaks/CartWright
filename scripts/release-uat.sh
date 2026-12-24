#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [ ! -f .env ]; then
  echo "release-uat: repo-root .env is required" >&2
  exit 1
fi
set -a; . ./.env; set +a
docker start cartwright-pg cartwright-redis 2>/dev/null || true
docker network inspect cartwright-net >/dev/null 2>&1 || docker network create cartwright-net
docker network connect cartwright-net cartwright-pg 2>/dev/null || true
docker network connect cartwright-net cartwright-redis 2>/dev/null || true

COMPOSE="docker compose -f docker-compose.yml -f compose.uat.yml"
echo "==> build"
$COMPOSE build --pull backend

run_manage() {
  docker run --rm --network cartwright-net \
    --env-file .env \
    -e DATABASE_URL \
    -e PGOPTIONS \
    -e REDIS_URL \
    -e DJANGO_SECRET_KEY \
    -e DJANGO_ENV \
    -e DJANGO_ALLOWED_HOSTS \
    -e CSRF_TRUSTED_ORIGINS \
    "${CARTWRIGHT_IMAGE:-cartwright-backend:latest}" \
    python manage.py "$@"
}

echo "==> migrate"
# task: #121 delta3 - same emitted pause-writes warning as release.sh; this script also migrates live catalogue data.
echo "WARNING (#121): PAUSE catalogue/variant-admin writes NOW - migrate is about to run. Rerun-safe/idempotent."
echo "WARNING (#121): a variant created mid-run can leave an extra Default variant - delete the unintended Default afterwards."
# Long index/backfill migrations outlive the request caps; PGOPTIONS is
# appended last to the connection options, so it wins for this command.
# Table-lock waits stay short regardless (common/lock_safe_migrate.py).
export PGOPTIONS='-c statement_timeout=0 -c lock_timeout=0 -c idle_in_transaction_session_timeout=0'
run_manage migrate --noinput
unset PGOPTIONS
# #122 C2 (S1): same fail-loud TOTP backfill as release.sh - plain call under
# `set -euo pipefail`, no swallowing, idempotent; a failure stops the release
# before collectstatic instead of leaving legacy plaintext secrets at rest.
echo "==> backfill_totp_encryption"
run_manage backfill_totp_encryption
echo "==> collectstatic"
run_manage collectstatic --noinput
# Worker+beat BEFORE the backend --wait: that wait gates on /health/, which
# reports degraded while the outbox is stale, so the drain must be running
# (and able to clear the stale row) before the web healthcheck is judged.
# Plain up, no --wait: worker/beat have no healthcheck (their image
# HEALTHCHECK probes /health/, which Celery containers do not serve).
echo "==> worker+beat"
$COMPOSE up -d --no-deps worker beat
echo "==> up"
$COMPOSE up -d --no-deps --wait --wait-timeout 180 backend
echo "==> health"
curl -fsS -H "Host: api.boredompeaks.me" -H "X-Forwarded-Proto: https" http://127.0.0.1:8000/health/ | head -c 250
echo
echo "release-uat OK"