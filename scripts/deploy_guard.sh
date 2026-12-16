#!/usr/bin/env bash
# Health-gated deploy with automatic rollback to the recorded-good image.
#
#   CARTWRIGHT_IMAGE=ghcr.io/...:v0.2.0@sha256:<digest> \
#   PREVIOUS_IMAGE=ghcr.io/...:v0.1.0@sha256:<digest> \
#     scripts/deploy_guard.sh [--dry-run]
#
# Images must be immutable: a @sha256: digest, or an explicit recorded tag
# (never :latest, never a bare mutable name). If PREVIOUS_IMAGE is unset it
# is captured from the running backend container before anything changes;
# if that capture is impossible the guard refuses (fail-closed) rather
# than guessing a rollback target.
#
# PR203-delta1: `up --wait` over worker/beat (healthcheck disabled) verified
# on Compose 2.40.3; older Compose may refuse --wait for such services.
# Verification is sustained, not one probe: compose --wait health first,
# then /health/ must succeed HEALTH_PROBES_REQUIRED times in a row, spaced
# HEALTH_INTERVAL_SECONDS apart, all inside a bounded deadline.
#
# Exit codes: 0 = candidate healthy (sustained)
#             1 = rolled back (message says whether rollback is healthy)
#             2 = bad usage / lock held / image unusable / ambiguous state
# Nothing is pushed and no secret is ever printed; step logs are
# timestamped (UTC) so a deploy transcript matches journal/Grafana time.
#
# Compose layering: COMPOSE_FILES is a colon-separated list layered in
# order (default: docker-compose.yml), exactly like release-uat.sh layers
# compose.uat.yml. The guard-only override docker-compose.guard.yml is
# always layered last so CARTWRIGHT_IMAGE actually reaches the services
# (the app file pins cartwright-backend:latest and is never edited). On UAT
# also set COMPOSE_NO_DEPS=1 so the bundled db/redis are never started:
#   COMPOSE_FILES=docker-compose.yml:compose.uat.yml COMPOSE_NO_DEPS=1 \
#     scripts/deploy_guard.sh

set -euo pipefail

cd "$(dirname "$0")/.." || exit 2

COMPOSE_FILES=${COMPOSE_FILES:-${COMPOSE_FILE:-docker-compose.yml}}
GUARD_OVERRIDE=${DEPLOY_GUARD_OVERRIDE:-docker-compose.guard.yml}
COMPOSE_NO_DEPS=${COMPOSE_NO_DEPS:-0}
CANDIDATE=${CARTWRIGHT_IMAGE:-}
PREVIOUS=${PREVIOUS_IMAGE:-}
HEALTH_URL=${HEALTH_URL:-http://127.0.0.1:8000/health/}
WAIT_SECONDS=${WAIT_SECONDS:-180}
HEALTH_PROBES_REQUIRED=${HEALTH_PROBES_REQUIRED:-3}
HEALTH_INTERVAL_SECONDS=${HEALTH_INTERVAL_SECONDS:-10}
SERVICES=${APP_SERVICES:-"backend worker beat"}
# Lock lives in the checkout (deploy-user-owned), not shared /tmp where an
# unprivileged account could pre-create it and DoS the deploy account.
LOCK_FILE=${DEPLOY_GUARD_LOCK_FILE:-.deploy_guard.lock}
DRY_RUN=0

case "${1:-}" in
  --dry-run) DRY_RUN=1 ;;
  "") ;;
  *) echo "deploy_guard: usage: deploy_guard.sh [--dry-run]" >&2; exit 2 ;;
esac
[ $# -le 1 ] || { echo "deploy_guard: usage: deploy_guard.sh [--dry-run]" >&2; exit 2; }

log() { printf '%s deploy_guard: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
fail() { printf '%s deploy_guard: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; exit 2; }

# Single-deploy lock: a second guard (or a release.sh racing it) must fail
# loudly, never interleave two rollbacks. Released on EXIT via the fd.
exec 200>"$LOCK_FILE"
flock -n 200 || fail "another deploy_guard holds $LOCK_FILE -- refusing to race it"
trap 'exec 200>&-' EXIT

[ -n "$CANDIDATE" ] || fail "CARTWRIGHT_IMAGE is required"

# Split the layered list deliberately (paths contain no colons on Linux).
COMPOSE_ARGS=()
IFS=: read -r -a COMPOSE_FILE_ARR <<< "$COMPOSE_FILES"
for compose_file in "${COMPOSE_FILE_ARR[@]}"; do
  [ -f "$compose_file" ] || fail "compose file not found: $compose_file"
  COMPOSE_ARGS+=(-f "$compose_file")
done
[ -f "$GUARD_OVERRIDE" ] || fail "guard override not found: $GUARD_OVERRIDE"
COMPOSE_ARGS+=(-f "$GUARD_OVERRIDE")
UP_EXTRA_ARGS=()
[ "$COMPOSE_NO_DEPS" = "1" ] && UP_EXTRA_ARGS+=(--no-deps)

immutable() {
  # Final path component only: a registry port (myreg:5000/app) is not a
  # tag. Accept @sha256:<digest> (preferred) or an explicit non-latest tag
  # on that component; port-only refs reject.
  local base=${1##*/}
  case "$base" in
    *@sha256:*) return 0 ;;
    *:*)
      local tag=${base##*:}
      [ "$tag" != "latest" ] && [ -n "$tag" ]
      ;;
    *) return 1 ;;
  esac
}
immutable "$CANDIDATE" || fail "CARTWRIGHT_IMAGE must be digest- or explicit-tag-pinned (never :latest/bare): $CANDIDATE"

read -r -a SERVICE_ARR <<< "$SERVICES"

compose() {
  local image=$1
  shift
  CARTWRIGHT_IMAGE="$image" docker compose "${COMPOSE_ARGS[@]}" "$@"
}

if [ -z "$PREVIOUS" ]; then
  log "capturing previously-recorded-good image from the running backend"
  previous_container=$(compose "$CANDIDATE" ps -q backend 2>/dev/null || true)
  [ -n "$previous_container" ] || fail "cannot capture rollback image (no running backend); set PREVIOUS_IMAGE explicitly"
  PREVIOUS=$(docker inspect --format '{{.Image}}' "$previous_container" 2>/dev/null || true)
  [ -n "$PREVIOUS" ] || fail "cannot capture rollback image from $previous_container; set PREVIOUS_IMAGE explicitly"
fi
immutable "$PREVIOUS" || fail "PREVIOUS_IMAGE must be digest- or explicit-tag-pinned (never :latest/bare): $PREVIOUS"
[ "$CANDIDATE" != "$PREVIOUS" ] || fail "candidate and rollback images are identical -- nothing to guard"

image_usable() {
  # Local image id (sha256:...) has no registry manifest; everything else
  # must resolve in the registry or already exist locally. Bounded.
  case "$1" in
    sha256:*) docker image inspect "$1" >/dev/null 2>&1 ;;
    *) timeout 30 docker manifest inspect "$1" >/dev/null 2>&1 \
         || docker image inspect "$1" >/dev/null 2>&1 ;;
  esac
}

healthy_once() { curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; }

# Sustained health: HEALTH_PROBES_REQUIRED consecutive successes, spaced,
# inside an absolute deadline derived from WAIT_SECONDS. Fail-closed: any
# ambiguous state (probe errors, window expiry) returns non-zero.
wait_sustained_health() {
  local label=$1 streak=0 deadline
  deadline=$(( $(date +%s) + WAIT_SECONDS ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if healthy_once; then
      streak=$((streak + 1))
      log "$label: /health/ ok ($streak/$HEALTH_PROBES_REQUIRED)"
      [ "$streak" -ge "$HEALTH_PROBES_REQUIRED" ] && return 0
    else
      streak=0
      log "$label: /health/ not yet answering"
    fi
    sleep "$HEALTH_INTERVAL_SECONDS"
  done
  return 1
}

rollback() {
  log "DEPLOY_GUARD_ROLLBACK_START rolling back to $PREVIOUS"
  if compose "$PREVIOUS" up -d "${UP_EXTRA_ARGS[@]}" --wait --wait-timeout "$WAIT_SECONDS" "${SERVICE_ARR[@]}"; then
    if wait_sustained_health "rollback"; then
      log "DEPLOY_GUARD_ROLLBACK_COMPLETE healthy on $PREVIOUS"
    else
      log "DEPLOY_GUARD_ROLLBACK_UNHEALTHY previous image also failing -- page the operator NOW" >&2
    fi
  else
    log "DEPLOY_GUARD_ROLLBACK_FAILED compose could not restore $PREVIOUS -- page the operator NOW" >&2
  fi
  exit 1
}

if [ "$DRY_RUN" = "1" ]; then
  log "dry-run: would deploy $CANDIDATE (services: $SERVICES), roll back to $PREVIOUS on failure"
  log "dry-run: would require $HEALTH_PROBES_REQUIRED consecutive /health/ successes"
  exit 0
fi

image_usable "$CANDIDATE" || fail "candidate image not resolvable locally or in the registry: $CANDIDATE"
image_usable "$PREVIOUS" || fail "rollback image not resolvable locally or in the registry: $PREVIOUS"

log "deploying $CANDIDATE (rollback target $PREVIOUS)"
if ! compose "$CANDIDATE" up -d "${UP_EXTRA_ARGS[@]}" --wait --wait-timeout "$WAIT_SECONDS" "${SERVICE_ARR[@]}"; then
  log "compose health failed for $CANDIDATE; rolling back" >&2
  rollback
fi

if wait_sustained_health "candidate"; then
  log "healthy on $CANDIDATE (sustained)"
  exit 0
fi

log "$HEALTH_URL never sustained healthy; rolling back to $PREVIOUS" >&2
rollback
