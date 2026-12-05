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
  'BACKUP_DIR is not set. Name the absolute HOST directory the dumps are in, e.g. BACKUP_DIR=/srv/cartwright-store/backups (see backend/docs/deploy-runbook.md, "Backups").'
case "$BACKUP_DIR" in
/*) ;;
*) fail "BACKUP_DIR must be an absolute host path (got '$BACKUP_DIR'); a relative path depends on the working directory of whatever runs the scheduler." ;;
esac
[ -d "$BACKUP_DIR" ] || fail "BACKUP_DIR '$BACKUP_DIR' is not a directory."

# Fixed-width UTC stamps sort chronologically, so the last match is the newest.
latest=""
for candidate in "$BACKUP_DIR"/cartwright-*.dump; do
  [ -f "$candidate" ] || continue
  latest=$candidate
done
[ -n "$latest" ] || fail \
  "no cartwright-*.dump in '$BACKUP_DIR'; take a backup before scheduling the drill."
[ -f "${latest}.manifest.json" ] || fail \
  "no manifest beside '$(basename "$latest")'; the drill cannot verify an artifact without the manifest backup_db writes."

compose() { docker compose -f "$COMPOSE_FILE" "$@"; }

# The dump directory is bind-mounted at a fixed container path, exactly as in
# backup.sh, so the host and container views cannot drift apart.
manage() {
  compose run --rm -T \
    -v "$BACKUP_DIR:$CONTAINER_BACKUP_DIR" \
    -e BACKUP_DIR="$CONTAINER_BACKUP_DIR" \
    "$SERVICE" python manage.py "$@"
}

log "verifying $(basename "$latest")"
manage restore_drill --from-backup "$CONTAINER_BACKUP_DIR/$(basename "$latest")"