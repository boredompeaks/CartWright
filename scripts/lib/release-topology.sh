#!/usr/bin/env bash
# Shared by backup.sh and restore-drill.sh: a one-shot `compose run` must join
# the same database topology as the release, or it cannot resolve the server.
# The UAT release starts standalone PostgreSQL as `cartwright-pg` on the
# external `cartwright-net` (compose.uat.yml, release-uat.sh); the base release
# uses the bundled `db` service. `auto` detects that actual database, and the
# explicit knob keeps hosts deterministic. UAT must not start the unused
# bundled database.
#
# Callers set COMPOSE_FILE and define fail() first. Sets `topology`,
# `COMPOSE_FILES` and `COMPOSE_RUN_ARGS`.

select_release_topology() {  # <knob-name> <knob-value>
  local knob=$1 value=$2
  : "${COMPOSE_FILE:?the caller must set COMPOSE_FILE}"
  case "$value" in
    auto)
      if docker inspect cartwright-pg >/dev/null 2>&1; then
        topology=uat
      else
        topology=base
      fi
      ;;
    base|uat) topology=$value ;;
    *) fail "$knob must be auto, base or uat (got '$value')." ;;
  esac

  COMPOSE_FILES=(-f "$COMPOSE_FILE")
  COMPOSE_RUN_ARGS=()
  if [ "$topology" = uat ]; then
    [ -f compose.uat.yml ] || fail \
      'UAT topology selected but compose.uat.yml is missing; it attaches the one-shot backend to cartwright-net.'
    COMPOSE_FILES+=(-f compose.uat.yml)
    COMPOSE_RUN_ARGS+=(--no-deps)
  fi
}

# The image's own user cannot write a host directory, so the one-shot container
# runs as the directory's owner. Never as root: a root-owned directory keeps the
# image user and the write is refused.
run_as_owner_of() {  # <host-dir>
  local owner
  owner=$(stat -L -c '%u:%g' "$1" 2>/dev/null || stat -L -f '%u:%g' "$1")
  if [ "${owner%%:*}" = 0 ]; then
    printf '%s is owned by root; give it to the user who runs backups.\n' "$1" >&2
  else
    COMPOSE_RUN_ARGS+=(--user "$owner")
  fi
}
