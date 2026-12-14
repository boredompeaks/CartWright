#!/usr/bin/env bash
# Monthly restore drill: restore the newest real backup artifact into an
# ephemeral database and verify it. Non-zero means the backup is unusable or
# the drill could not run; cron mails that.
#
# BACKUP_DIR is REQUIRED and absolute, the same contract as backup.sh. The
# drill needs pg_restore/createdb/dropdb/psql in the backend image (the same
# postgresql-client prerequisite as backup_db); see
# backend/docs/deploy-runbook.md ("Backups").

set -euo pipefail

cd "$(dirname "$0")/.."

COMPOSE_FILE=docker-compose.yml
SERVICE=backend
# Fixed in-container mount path, so the host and container views of the
# backup directory cannot drift apart.
CONTAINER_BACKUP_DIR=/backups

log() { printf '\n=== restore-drill: %s\n' "$*"; }
fail() { printf 'restore-drill: %s\n' "$*" >&2; exit 1; }

[ -f "$COMPOSE_FILE" ] || fail "$COMPOSE_FILE not found (run this from the repository)."
[ -f .env ] || fail \
  'no .env at the repository root - it carries the deploy secrets (see the env contract at the top of docker-compose.yml). It is git-ignored and must never be committed.'

BACKUP_DIR=${BACKUP_DIR:-}
[ -n "$BACKUP_DIR" ] || fail \
  'BACKUP_DIR is not set. Name the absolute HOST directory the dumps are in, e.g. BACKUP_DIR=/srv/perfume-store/backups (see backend/docs/deploy-runbook.md, "Backups").'
case "$BACKUP_DIR" in
/*) ;;
*) fail "BACKUP_DIR must be an absolute host path (got '$BACKUP_DIR'); a relative path depends on the working directory of whatever runs the scheduler." ;;
esac
[ -d "$BACKUP_DIR" ] || fail "BACKUP_DIR '$BACKUP_DIR' is not a directory."

# Fixed-width UTC stamps sort chronologically, so the last match is the newest.
# Only the writer's stamped shapes (including its -N collision suffix) are
# candidates: an operator's renamed archive must not mask a newer backup.
# Both prefixes are candidates during the rename transition: the writer
# emits cartwright-*, legacy perfume-* dumps stay drillable until they age
# out, and the newest stamp wins regardless of prefix. cartwright- globs
# run first and the comparison is strict, so an exact stamp+suffix tie
# deterministically keeps the current-prefix dump.
STAMP_SUFFIX='[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z'
STAMP_GLOBS=("cartwright-$STAMP_SUFFIX" "perfume-$STAMP_SUFFIX")
STAMP_RE='^(cartwright|perfume)-([0-9]{8}T[0-9]{6}Z)(-([0-9]+))?\.dump$'
latest=""
latest_key=""
for stamp_glob in "${STAMP_GLOBS[@]}"; do
  # shellcheck disable=SC2231  # stamp_glob is a glob pattern, not a word list.
  for candidate in "$BACKUP_DIR"/$stamp_glob.dump "$BACKUP_DIR"/$stamp_glob-[0-9]*.dump; do
    [ -f "$candidate" ] || continue
    name=${candidate##*/}
    [[ "$name" =~ $STAMP_RE ]] || continue
    stamp=${BASH_REMATCH[2]}
    suffix=${BASH_REMATCH[4]:-0}
    # A same-second -N dump was written after the bare name, so compare the
    # stamp first and then the collision number, not the raw '.' versus '-'.
    printf -v key '%s-%010d' "$stamp" "$((10#$suffix))"
    if [ -z "$latest" ] || [[ "$key" > "$latest_key" ]]; then
      latest=$candidate
      latest_key=$key
    fi
  done
done
[ -n "$latest" ] || fail \
  "no cartwright-*.dump or perfume-*.dump in '$BACKUP_DIR'; take a backup before scheduling the drill."
[ -f "${latest}.manifest.json" ] || fail \
  "no manifest beside '$(basename "$latest")'; the drill cannot verify an artifact without the manifest backup_db writes."

# Match the release topology. The UAT release starts standalone PostgreSQL as
# `perfume-pg` on the external `perfume-net`; the base release uses the bundled
# `db` service. `auto` detects that actual database, and the explicit knob
# keeps hosts deterministic. UAT must not start the unused bundled database.
RESTORE_DRILL_TOPOLOGY=${RESTORE_DRILL_TOPOLOGY:-auto}
case "$RESTORE_DRILL_TOPOLOGY" in
  auto)
    if docker inspect perfume-pg >/dev/null 2>&1; then
      topology=uat
    else
      topology=base
    fi
    ;;
  base|uat) topology=$RESTORE_DRILL_TOPOLOGY ;;
  *) fail "RESTORE_DRILL_TOPOLOGY must be auto, base or uat (got '$RESTORE_DRILL_TOPOLOGY')." ;;
esac

COMPOSE_FILES=(-f "$COMPOSE_FILE")
COMPOSE_RUN_ARGS=()
if [ "$topology" = uat ]; then
  [ -f compose.uat.yml ] || fail \
    'UAT topology selected but compose.uat.yml is missing; it attaches the drill to perfume-net.'
  COMPOSE_FILES+=(-f compose.uat.yml)
  COMPOSE_RUN_ARGS+=(--no-deps)
fi

compose() { docker compose "${COMPOSE_FILES[@]}" "$@"; }

# The dump directory is bind-mounted at a fixed container path, exactly as in
# backup.sh, so the host and container views cannot drift apart.
manage() {
  compose run --rm -T "${COMPOSE_RUN_ARGS[@]}" \
    -v "$BACKUP_DIR:$CONTAINER_BACKUP_DIR" \
    -e BACKUP_DIR="$CONTAINER_BACKUP_DIR" \
    "$SERVICE" python manage.py "$@"
}

log "verifying $(basename "$latest") ($topology topology)"
manage restore_drill --from-backup "$CONTAINER_BACKUP_DIR/$(basename "$latest")"
