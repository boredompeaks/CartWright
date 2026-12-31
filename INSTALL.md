# Install and upgrade the core

Start with [QUICKSTART.md](QUICKSTART.md) if this is your first run.

## Install the core

A trial on your own machine, from the repo root. Needs Docker with Compose,
`openssl`, `curl` and a bash shell (Git Bash on Windows).

```bash
./scripts/init.sh
```

It creates a local-trial `.env` if none exists, builds and starts the store,
waits for the health check, and seeds shipping methods. It is safe to run again:
an existing `.env` is kept unchanged. Follow the commands it prints to create
the superuser and enrol MFA with an authenticator app.

`docker compose up` on its own never migrates the database; the script uses
`scripts/release.sh`, which is also what to run after every update.

### Doing it by hand

`.env` is git-ignored; never commit it. From the repo root:

```bash
cp backend/.env.example .env

# Secrets, for every install. A later line wins over an earlier one.
cat >> .env <<EOF
DJANGO_SECRET_KEY=$(openssl rand -hex 32)
POSTGRES_PASSWORD=$(openssl rand -hex 16)
TOTP_ENCRYPTION_KEY=$(openssl rand -base64 32 | tr '+/' '-_')
EOF
```

**Local trial only**, on your own machine: plain HTTP, mail printed to the logs.
A real deployment skips this step.

```bash
cat >> .env <<EOF
DJANGO_ENV=local
SECURE_SSL_REDIRECT=false
SECURE_HSTS_SECONDS=0
NUM_PROXIES=0
EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend
EOF
```

Then, for both:

```bash
bash scripts/release.sh                 # build, migrate, start the core
curl http://localhost:8000/health/
docker compose ps
```

Admin sign-in needs a second factor. Create the superuser, then enroll it with
the same username, and add the printed secret to an authenticator app:

```bash
docker compose exec backend python manage.py createsuperuser
docker compose exec backend python manage.py enroll_superuser_mfa <username>
```

It also prints recovery codes. If the phone is lost, run it again with `--reset`.

Checkout needs a shipping method; this creates two, whose amounts you can
change in the admin:

```bash
docker compose exec backend python manage.py seed_shipping_methods
```

Sign in at `http://localhost:8000/admin/` with the password and the current
code. The catalogue starts empty: add a product with at least one variant (a name
and a price), save it, then give it stock by selecting it in the product list and
running "Adjust stock of selected products…". A product with two or more
variants is stocked
[through the API](INTEGRATION.md#staff-roles-and-variant-stock), by an account
with the `inventory` or `admin` staff role.

After changing `.env`, run `docker compose up -d` again. Other staff accounts
need an enrollment token from their user page in the admin: see
[Staff second factor](INTEGRATION.md#staff-second-factor).

Customer verification and password-reset mails are printed by
`docker compose logs backend worker`. Their links point at `FRONTEND_URL`, your
storefront.

### A real deployment

Skip the local trial step: do not use a local-trial `.env` for a deployment. From
a fresh checkout, run `./scripts/init.sh --production`; it writes the keys to
`.env` and lists what is still needed. If `.env` already exists, it is kept
unchanged and the list is printed; a local-trial `.env` is refused.

Fill in `.env`: your hosts and origins, SMTP, `SENTRY_DSN` and
`ALERT_RECIPIENTS`, with `DJANGO_ENV=production`. `NUM_PROXIES` is the number of
proxies in front (compose assumes 2). At 0 behind a proxy all customers share
one rate limit. See `backend/docs/deploy-runbook.md`.
Use strong database and Grafana passwords; Redis has none, so never publish it.

**Required before taking real orders:** the payment gateway keys, the payment
webhook ([how](INTEGRATION.md#payments-before-taking-real-orders)), and SMTP with
`ALERT_RECIPIENTS`; with either blank, staff get no payment alerts.

Then start the store:

```bash
bash scripts/release.sh
```

Back up `.env`: without it, staff sign-in codes and the database cannot be
recovered.

Without a storefront, `INTEGRATION.md` shows
[staff sign-in](INTEGRATION.md#staff-second-factor),
[roles and variant stock](INTEGRATION.md#staff-roles-and-variant-stock) and
[a guest order](INTEGRATION.md#a-guest-order) by API.

### Back up and check the backup

As a normal (not root) user, from the repo root:

```bash
BACKUP_DIR="$HOME/cartwright-backups" ./scripts/backup.sh
BACKUP_DIR="$HOME/cartwright-backups" ./scripts/restore-drill.sh
```

The directory is created private to you, and so are the dumps. The second
command restores the newest dump into a temporary database and compares it with
the counts taken at backup time. Scheduling, off-server copies and a real
restore: `backend/docs/deploy-runbook.md` ("Backups").

## Upgrading

From a source checkout, as a normal user:

1. Pause catalogue and variant edits.
2. `git fetch --tags && git checkout <version>`
3. Back up (above), with the new version's script. The old containers keep running.
4. `bash scripts/release.sh` - migrates before the new web code starts.
5. `curl http://localhost:8000/health/`
6. Coming from a build older than 1.0.0:
   `docker compose exec backend python manage.py backfill_variants`

`docker compose up -d --build` skips the migrations. `release.sh` always builds
from the checkout, even when `CARTWRIGHT_IMAGE` names a published image, so
with a published image use the CLI (`pip install ./cli`) instead:

```bash
cartwright pull --tag <version>
cartwright up --tag <version> --migrate
docker compose exec backend python manage.py backfill_totp_encryption
docker compose exec backend python manage.py backfill_variants  # from before 1.0.0
```

### Replacing a placeholder secret key

The app needs its own `DJANGO_SECRET_KEY` of 32 or more characters; an install
that used a shorter or example value no longer starts. Put a new one in `.env`
(`openssl rand -hex 32`) after the backup and before `release.sh`.

A new key signs everyone out: access and refresh tokens, admin sessions,
remembered MFA devices, and emailed verification and password-reset links stop
working. Accounts, passwords, orders, carts and MFA enrollments are kept, because
`TOTP_ENCRYPTION_KEY` is separate. Change that one only as below.

### Replacing a blank or example `TOTP_ENCRYPTION_KEY`

It encrypts the MFA secrets, so re-encrypt them **before** upgrading, on the
running install. Back up first, then, from the repo root:

```bash
OLD=$(docker compose exec -T backend python manage.py shell -v0 -c 'from django.conf import settings; print(settings.TOTP_ENCRYPTION_KEY)')
NEW=$(openssl rand -base64 32 | tr '+/' '-_')
docker compose exec -e TOTP_ROTATION_OLD_KEY="$OLD" -e TOTP_ROTATION_NEW_KEY="$NEW" backend python manage.py rotate_totp_encryption_key --apply
printf '\nTOTP_ENCRYPTION_KEY=%s\n' "$NEW" >> .env
```

Then upgrade with the steps above. MFA sign-in fails between the rotation and
the end of `release.sh`. No staff member should enrol or reset MFA
in that window. A blank key means it was derived from
`DJANGO_SECRET_KEY`, so do this before changing that one too.

Rolling back: `backend/docs/deploy-runbook.md`.
