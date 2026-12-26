#!/usr/bin/env bash
# One-command local trial: create .env if absent, then build, migrate and wait
# for /health/. --production and --env-only write .env and start nothing.

set -euo pipefail

cd "$(dirname "$0")/.."

MODE=local
STOP_AFTER_ENV=0

log() { printf '\n=== init: %s\n' "$*"; }
fail() { printf 'init: %s\n' "$*" >&2; exit 1; }

print_admin_commands() {
  printf '\nCreate the superuser, then enroll the authenticator app:\n'
  printf '  docker compose exec backend python manage.py createsuperuser\n'
  printf '  docker compose exec backend python manage.py enroll_superuser_mfa <username>\n'
}

print_production_todo() {
  cat <<'EOF'

Still to do before real customers (in .env; add any key that has no line yet):
  DJANGO_ALLOWED_HOSTS     replace localhost with your API host name
  CSRF_TRUSTED_ORIGINS, CORS_ALLOWED_ORIGINS, FRONTEND_URL
                           your own https:// origins, not the localhost ones
  NUM_PROXIES              the number of proxies in front (unset means 2)
  HTTPS                    a TLS proxy in front of 127.0.0.1:8000
                           (backend/docs/deploy-runbook.md)
  EMAIL_HOST, EMAIL_PORT, EMAIL_HOST_USER, EMAIL_HOST_PASSWORD,
  DEFAULT_FROM_EMAIL       from your mail provider's SMTP settings page
  SENTRY_DSN               create a project at sentry.io and copy its DSN
  ALERT_RECIPIENTS         staff mailboxes for payment alerts, comma-separated
  RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET
                           Razorpay dashboard, API keys
  RAZORPAY_WEBHOOK_SECRET  run: openssl rand -hex 32, then give the same value to
                           a dashboard webhook for
                           https://<your-host>/api/v1/webhooks/razorpay/ with
                           payment.authorized, payment.captured, payment.failed
                           and refund.processed

Then run: bash scripts/release.sh
EOF
  print_admin_commands
  printf 'And create the shipping methods checkout needs:\n'
  printf '  docker compose exec backend python manage.py seed_shipping_methods\n'
  printf '\nBack up .env: without it, staff sign-in codes and the database cannot be recovered.\n'
}

usage() {
  cat <<'EOF'
Usage: ./scripts/init.sh [--production | --env-only | -h]

  (no arguments)  create a local-trial .env, start the stack and wait for health
  --production    create a production .env only; start nothing
  --env-only      create a local-trial .env only; start nothing
  -h              show this help
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --production)
      [ "$MODE" = local ] || fail 'choose only one of --production and --env-only.'
      MODE=production
      STOP_AFTER_ENV=1
      ;;
    --env-only)
      [ "$MODE" = local ] || fail 'choose only one of --production and --env-only.'
      MODE=local
      STOP_AFTER_ENV=1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      fail "unknown argument: $1 (try -h)"
      ;;
  esac
  shift
done

[ -f backend/.env.example ] || fail 'backend/.env.example not found (run this from the repository).'

# Full local mode must be able to start the stack: check every tool before
# touching the filesystem or looking at volumes.
if [ "$MODE" = local ] && [ "$STOP_AFTER_ENV" = 0 ]; then
  command -v docker >/dev/null 2>&1 || fail 'docker is not available.'
  if ! docker compose version >/dev/null 2>&1; then
    fail 'docker compose is not working; install the Compose plugin.'
  fi
  command -v curl >/dev/null 2>&1 || fail 'curl is not available.'
  command -v openssl >/dev/null 2>&1 || fail 'openssl is not available.'
fi

ENV_EXISTS=0
if [ -e .env ] || [ -L .env ]; then
  missing=$(awk '
    BEGIN {
      n = split("DJANGO_SECRET_KEY POSTGRES_PASSWORD TOTP_ENCRYPTION_KEY", keys, " ")
      out = ""
    }
    {
      line = $0
      sub(/\r$/, "", line)
      for (i = 1; i <= n; i++) {
        k = keys[i]
        if (index(line, k "=") == 1) {
          seen[k] = 1
          value = substr(line, length(k) + 2)
          gsub(/^[ \t]+|[ \t]+$/, "", value)
          if (value != "") filled[k] = 1
        }
      }
    }
    END {
      for (i = 1; i <= n; i++) {
        k = keys[i]
        if (!seen[k]) item = k " (missing)"
        else if (!filled[k]) item = k " (empty)"
        else continue
        out = out (out == "" ? "" : ", ") item
      }
      print out
    }
  ' .env)
  if [ -n "$missing" ]; then
    printf 'init: empty or missing: %s\n' "$missing"
    fail 'refusing to overwrite existing .env; nothing was started.'
  fi
  printf 'init: empty or missing: none\n'

  django_env=$(awk '
    {
      line = $0
      sub(/\r$/, "", line)
      if (index(line, "DJANGO_ENV=") == 1) {
        value = substr(line, length("DJANGO_ENV=") + 1)
        gsub(/^[ \t]+|[ \t]+$/, "", value)
        last = value
        seen = 1
      }
    }
    END { if (seen) print last }
  ' .env)
  if [ "$MODE" = local ]; then
    if [ "$django_env" != local ]; then
      fail 'this .env is not a local trial; use scripts/release.sh'
    fi
    if [ "$STOP_AFTER_ENV" = 1 ]; then
      printf 'init: .env already exists; it is kept and was not modified.\n'
      printf 'Nothing was started (--env-only).\n'
      exit 0
    fi
    printf 'init: Using the existing .env\n'
    ENV_EXISTS=1
  else
    if [ "$django_env" = local ]; then
      fail 'this .env is a local trial: set DJANGO_ENV=production and remove the other local trial lines. Nothing was changed.'
    fi
    printf 'init: .env already exists; it is kept and was not modified.\n'
    printf 'Nothing was started (--production).\n'
    print_production_todo
    exit 0
  fi
fi

if [ "$ENV_EXISTS" = 0 ]; then
  # Only a brand-new local .env can mismatch an old database volume.
  if [ "$MODE" = local ] && [ "$STOP_AFTER_ENV" = 0 ]; then
    if [ -n "${COMPOSE_PROJECT_NAME:-}" ]; then
      PROJECT_NAME=$COMPOSE_PROJECT_NAME
    else
      PROJECT_NAME=$(awk '/^name:[[:space:]]*/ { print $2; exit }' docker-compose.yml 2>/dev/null || true)
    fi
    PROJECT_NAME=${PROJECT_NAME:-cartwright-store}
    DB_VOLUME="${PROJECT_NAME}_postgres_data"
    # An unreachable daemon must not look like "no old volume".
    volumes=$(docker volume ls --format '{{.Name}}') ||
      fail 'cannot list docker volumes; is Docker running? Nothing was written.'
    if printf '%s\n' "$volumes" | grep -Fxq "$DB_VOLUME"; then
      printf 'init: existing database volume found: %s\n' "$DB_VOLUME" >&2
      printf 'init: it belongs to an earlier install with another database password.\n' >&2
      printf 'init: restore the old .env for this checkout, then run ./scripts/init.sh again. Nothing was started.\n' >&2
      exit 1
    fi
  fi

  previous_umask=$(umask)
  umask 077
  tmp=$(mktemp ./.env.XXXXXX)
  trap 'if [ -n "${tmp:-}" ]; then rm -f "$tmp"; fi' EXIT

  # tr drops the CR a Windows openssl.exe can print.
  django_secret_key=$(openssl rand -hex 32 | tr -d '\r')
  postgres_password=$(openssl rand -hex 16 | tr -d '\r')
  totp_encryption_key=$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '\r')

  INIT_MODE="$MODE" \
  INIT_DJANGO_SECRET_KEY="$django_secret_key" \
  INIT_POSTGRES_PASSWORD="$postgres_password" \
  INIT_TOTP_ENCRYPTION_KEY="$totp_encryption_key" \
  awk '
    BEGIN {
      local_mode = (ENVIRON["INIT_MODE"] == "local")
      sk = ENVIRON["INIT_DJANGO_SECRET_KEY"]
      pp = ENVIRON["INIT_POSTGRES_PASSWORD"]
      tk = ENVIRON["INIT_TOTP_ENCRYPTION_KEY"]
    }
    /^DJANGO_SECRET_KEY=/ {
      if (!sk_done) { print "DJANGO_SECRET_KEY=" sk; sk_done = 1 }
      next
    }
    /^POSTGRES_PASSWORD=/ {
      if (!pp_done) { print "POSTGRES_PASSWORD=" pp; pp_done = 1 }
      next
    }
    /^TOTP_ENCRYPTION_KEY=/ {
      if (!tk_done) { print "TOTP_ENCRYPTION_KEY=" tk; tk_done = 1 }
      next
    }
    local_mode && /^DJANGO_ENV=/ {
      if (!env_done) { print "DJANGO_ENV=local"; env_done = 1 }
      next
    }
    local_mode && /^SECURE_SSL_REDIRECT=/ {
      if (!ssl_done) { print "SECURE_SSL_REDIRECT=false"; ssl_done = 1 }
      next
    }
    local_mode && /^SECURE_HSTS_SECONDS=/ {
      if (!hsts_done) { print "SECURE_HSTS_SECONDS=0"; hsts_done = 1 }
      next
    }
    local_mode && /^NUM_PROXIES=/ {
      if (!proxies_done) { print "NUM_PROXIES=0"; proxies_done = 1 }
      next
    }
    local_mode && /^EMAIL_BACKEND=/ {
      if (!mail_done) { print "EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend"; mail_done = 1 }
      next
    }
    { print }
    END {
      if (!sk_done) print "DJANGO_SECRET_KEY=" sk
      if (!pp_done) print "POSTGRES_PASSWORD=" pp
      if (!tk_done) print "TOTP_ENCRYPTION_KEY=" tk
      if (local_mode) {
        if (!env_done) print "DJANGO_ENV=local"
        if (!ssl_done) print "SECURE_SSL_REDIRECT=false"
        if (!hsts_done) print "SECURE_HSTS_SECONDS=0"
        if (!proxies_done) print "NUM_PROXIES=0"
        if (!mail_done) print "EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend"
      }
    }
  ' backend/.env.example > "$tmp"

  chmod 600 "$tmp"
  mv -f "$tmp" .env
  tmp=""
  umask "$previous_umask"

  if [ "$MODE" = production ]; then
    printf 'Wrote production .env (mode 600).\n'
    print_production_todo
    exit 0
  fi

  printf 'Wrote local-trial .env (mode 600).\n'

  if [ "$STOP_AFTER_ENV" = 1 ]; then
    printf 'Nothing was started (--env-only).\n'
    printf '\nAdmin: http://localhost:8000/admin/\n'
    printf 'API:   http://localhost:8000/api/v1/\n'
    printf 'Back up .env: without it, staff sign-in codes and the database cannot be recovered.\n'
    exit 0
  fi
fi

log 'build, migrate and start the stack'
if ! bash scripts/release.sh; then
  printf 'init: start failed. Show logs with: docker compose logs backend worker\n' >&2
  exit 1
fi

HEALTH_URL=http://localhost:8000/health/
log "wait for $HEALTH_URL (up to 120s)"
deadline=$(( $(date +%s) + 120 ))
while ! curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; do
  if [ "$(date +%s)" -ge "$deadline" ]; then
    printf 'init: %s did not become healthy within 120 seconds.\n' "$HEALTH_URL" >&2
    printf 'init: show logs with: docker compose logs backend worker\n' >&2
    exit 1
  fi
  sleep 1
done

# Only into an empty table: the command keeps edits, but would bring back a
# method the developer deleted.
SEED="from django.core.management import call_command; from shipping.models import ShippingMethod; ShippingMethod.objects.exists() or call_command('seed_shipping_methods')"
if ! docker compose exec -T backend python manage.py shell -v0 -c "$SEED"; then
  printf 'init: warning: seeding shipping methods failed; continuing.\n' >&2
fi

printf '\nThe store is running.\n'
printf 'Admin: http://localhost:8000/admin/\n'
printf 'API:   http://localhost:8000/api/v1/\n'

if [ -t 0 ]; then
  printf 'Create an admin now? Type a username, or press Enter to skip: '
  if ! read -r admin_username; then
    admin_username=""
  fi
  if [ -n "$admin_username" ]; then
    if ! docker compose exec backend python manage.py createsuperuser --username "$admin_username"; then
      printf 'init: warning: superuser creation failed. You can create one later.\n' >&2
      print_admin_commands
    elif ! docker compose exec backend python manage.py enroll_superuser_mfa "$admin_username"; then
      printf 'init: warning: MFA enrollment failed. You can create one later.\n' >&2
      print_admin_commands
    fi
  else
    print_admin_commands
  fi
else
  print_admin_commands
fi

printf '\nBack up .env: without it, staff sign-in codes and the database cannot be recovered.\n'
