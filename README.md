# Cartwright

Cartwright is a headless commerce core: a Django/DRF commerce API (accounts,
catalog, session cart, orders, coupons, payments through a swappable provider,
shipping, returns, audit) with its admin.

**The core is what you deploy.** The Next.js storefront in `frontend/` is a
reference client to read, copy or replace; the core runs without it.

The core is meant to be extended, not forked: storefronts and integrations sit
on top of the API. Configuration is environment-driven
(`.env` at runtime; the `.env.example` files and `backend/.env.reference` document
the keys); no secret or
deployment URL lives in code.

- **`backend/`** — Django 6.1 / Django REST Framework commerce API: JWT
  accounts, session cart, orders and coupons, the payment-provider seam
  (Razorpay adapter by default), inventory reservations, shipping, returns,
  Celery async sweeps, ops `/health/`. Start at `backend/README.md` (API map,
  layout) and `backend/docs/architecture.md` (how the pieces fit together).
  API docs: the committed OpenAPI schema at `backend/docs/openapi.yaml`
  (staff-only live UI at `/api/v1/schema/swagger-ui/`); CI fails when the
  file no longer matches the generator output.
- **`frontend/`** — reference storefront (Next.js 16). Start at
  `frontend/PLAN.md` (route map, API surface, money rules).
- **`backend/docs/`** — the documentation ledger set (see
  [Documentation gates & ledgers](#documentation-gates--ledgers)).
- **`BACKEND_REQUESTS.md`** — cross-repo gaps the frontend team logged.

> Deployment identifiers (container image, compose network, Cloudflare worker,
> backup filenames, database users) still carry the historical project name
> until the infrastructure rename lands; the product is Cartwright.

## Stack

| Piece | Choice | Where it is pinned |
|---|---|---|
| API server | Gunicorn serving Django 6.1 + DRF | `backend/Dockerfile` CMD, `Procfile` |
| Database | PostgreSQL 17 — the authoritative engine (SQLite is a development fallback only) | `docker-compose.yml`, `.github/workflows/backend-tests.yml` |
| Async | Celery 5.6.3 worker + beat on Redis; client pinned redis 8.1.0 | `backend/requirements.lock`, `backend/config/celery.py` |
| Cache/throttle | LocMem by default; Redis when `REDIS_URL` is declared (one knob: broker, result backend, DRF throttle cache) | `backend/.env.example`, `backend/config/settings.py` |
| Static files | whitenoise, collected into the image at build time | `backend/Dockerfile` |
| Reference storefront | Next.js 16 + OpenNext → Cloudflare Worker (`test.boredompeaks.me`) | `frontend/wrangler.jsonc` |

## Install the core

A trial on your own machine. Needs Docker with Compose, `openssl`, `curl` and a
bash shell (Git Bash on Windows).

```bash
# from the repo root. .env is git-ignored; never commit it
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

`docker compose up` on its own never migrates the database; run
`scripts/release.sh` for the first start and after every update.

Admin sign-in needs a second factor. Create the superuser, then enroll it with
the same username, and add the printed secret to an authenticator app:

```bash
docker compose exec backend python manage.py createsuperuser
docker compose exec backend python manage.py enroll_superuser_mfa <username>
```

Checkout needs a shipping method; this creates two, whose amounts you can
change in the admin:

```bash
docker compose exec backend python manage.py seed_shipping_methods
```

Sign in at `http://localhost:8000/admin/` with the password and the current
code. The catalogue starts empty: add a product, then give it stock by selecting
it in the product list and running "Adjust stock". A product with two or more
variants is stocked
[through the API](INTEGRATION.md#staff-roles-and-variant-stock), by an account
with the `inventory` or `admin` staff role.

After changing `.env`, run `docker compose up -d` again. Other staff accounts
enrol through `/api/v1/account/mfa/setup/` and `confirm/`
(`backend/docs/openapi.yaml`).

Customer verification and password-reset mails are printed by
`docker compose logs backend worker`. Their links point at `FRONTEND_URL`, your
storefront.

### A real deployment

Skip the local trial step and fill in `.env`: your hosts and origins, SMTP,
`SENTRY_DSN` and `ALERT_RECIPIENTS`, with `DJANGO_ENV=production`. `NUM_PROXIES`
is the number of proxies in front (compose assumes 2). At 0 behind a proxy all
customers share one rate limit. See `backend/docs/deploy-runbook.md`.
Use strong database and Grafana passwords; Redis has none, so never publish it.

**Required before taking real orders:** the payment gateway keys, the payment
webhook ([how](INTEGRATION.md#payments-before-taking-real-orders)), and SMTP with
`ALERT_RECIPIENTS`; with either blank, staff get no payment alerts.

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

`docker compose up -d --build` skips the migrations. `release.sh` always builds
from the checkout, even when `CARTWRIGHT_IMAGE` names a published image, so
with a published image use the CLI (`pip install ./cli`) instead:

```bash
cartwright pull --tag <version>
cartwright up --tag <version> --migrate
docker compose exec backend python manage.py backfill_totp_encryption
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

## Run the reference storefront (optional)

With the core running, and Node 22:

```bash
# from frontend/
npm install
npm run dev        # http://localhost:3000
```

## Local development

### Backend in a venv

```powershell
# from backend/
python -m venv venv
venv\Scripts\pip install -r requirements.lock   # pinned + hash-checked; CI installs the same file
copy .env.example .env                          # app keys; settings loads .env through dotenv
# Then either set DJANGO_SECRET_KEY and TOTP_ENCRYPTION_KEY, or, for debugging
# on this machine only, DJANGO_DEBUG=true and DJANGO_ENV=local.
# PostgreSQL is authoritative. Point DATABASE_URL at a reachable PG 17 -
# for a host run that is your own container/instance with a published port
# (the compose `db` service is reachable only on the compose network).
# Unset, settings falls back to SQLite for a quick smoke run; CI certifies
# PostgreSQL only and asserts the engine before it runs the suite.
venv\Scripts\python manage.py migrate
venv\Scripts\python manage.py runserver
```

## Tests

```powershell
# Backend, from backend/ - PostgreSQL engine via DATABASE_URL, then coverage:
venv\Scripts\python -m coverage run manage.py test
venv\Scripts\python -m coverage report           # gate: fail_under = 90 (backend/.coveragerc)
venv\Scripts\python manage.py makemigrations --check --dry-run   # zero migration drift
```

CI runs exactly these on PostgreSQL 17 and judges failures as a set against
`scripts/pg_baseline.json`, alongside ruff, pre-commit, mypy and the doc
gates (`.github/workflows/backend-tests.yml`). The storefront's own gates
run in `frontend/`:

```powershell
npm run test          # vitest unit tests
npm run test:e2e      # playwright e2e
npm run build         # next build
```

## Celery: worker, beat, Redis

The background sweeps — reservation expiry, notification-outbox drain and
purge — are Celery tasks scheduled by beat (`CELERY_BEAT_*` cadences in
`backend/.env.reference`; the tasks in `backend/common/tasks.py` call the same
management commands a manual run uses). Compose ships the whole substrate:

| service | image | command |
|---|---|---|
| `redis`  | `redis:8-alpine` | image default (broker; throttle cache when `REDIS_URL` is declared) |
| `worker` | `cartwright-backend:latest` | `celery -A config worker -l info` |
| `beat`   | `cartwright-backend:latest` | `celery -A config beat -l info -s /tmp/celerybeat-schedule` |

`docker compose up -d --build` brings all of it up together; without beat
nothing ever schedules the sweeps, which is why beat is a service and not an
afterthought.

## Deploys

**Backend** — `.github/workflows/deploy.yml`, gated on a green `backend-tests`
run and a green `secret-scan` on the same commit, opt-in via the
`DEPLOY_ENABLED` repository variable. One ssh call executes the repo's release
script on the deploy host: `scripts/release-uat.sh` (the UAT flow over the
`cartwright-net` network; tracked executable, selected by deploy.yml's `-x`
test) when present, `scripts/release.sh` otherwise. `scripts/release.sh` is
also the manual/local release path, and its sequence is: build the image →
start db and redis (health-gated) → migration review (fail-closed
`makemigrations --check`) → migrate → collectstatic → recreate the backend
and wait for `/health/` → recreate worker and beat on the released image.

**Reference storefront** — `.github/workflows/frontend-deploy.yml` after a successful
`frontend-tests` push run on `spec-comp`/`integration` or `main` that touches
`frontend/**` or the workflow file itself: OpenNext build, then
`wrangler deploy` to the Cloudflare worker. It is not part of
`docker-compose.yml`; the backend compose stack never serves the storefront.

## Documentation gates & ledgers

- `python scripts/doc_claims.py` — scans the documentation a change touched
  (scope: `backend/docs/`) and fails on mechanically decidable claims that
  do not resolve: a quoted test name with no definition, a cited module that
  does not exist, a line reference past end of file. Undecidable prose is
  reported, never guessed at.
- `python scripts/changelog_figures.py check --base <sha>` — refuses any
  changelog floor figure that has no measured artifact behind it
  (`scripts/figures/`); the printer side is the `floor` subcommand, which
  runs the suite and prints the bullet instead of letting a number be typed.

The claim scan runs in CI (`backend-tests.yml`) and nightly over the whole
corpus (`doc-claims-nightly.yml`); the figure gate runs in CI
(`backend-tests.yml`). The ledgers live in `backend/docs/`:
`spec-run-state.md` (status and certified-floor index), `run/` (per-section
evidence files), `changes.md` (append-only changelog, one row per task) and
`conventions.md` (the coding rules every change is held to).

## Branch model

- `lane/a`, `lane/b` — builder lanes; each task commits on a lane branch and
  is merged into integration.
- `spec-comp`/`integration` — integration branch (dual names until the
  branch cutover; `integration` is the future name): pushes to either run
  the full backend gates.
- `feat/add-frontend`/`main` — promotion target (dual names until the
  cutover; `main` is the future name): PRs from the integration branch land
  here.
- `master` — frozen legacy: `deploy.yml` never treats it as a release branch
  (the default release branches are `spec-comp`, `feat/add-frontend` and
  `main`, with `integration` the future name for `spec-comp`) and promotions
  do not target it.

## Versioning & releases

The core is versioned with SemVer. `VERSION` is canonical and is mirrored in
`backend/VERSION`, both `pyproject.toml` files, the CLI `__version__`,
`frontend/package.json` and the root versions in `frontend/package-lock.json`
by `scripts/bump_version.py` (`check`/`apply`, guarded in CI); `CHANGELOG.md`
records releases and `RELEASING.md` is the process,
including the `:latest` policy.
Pushing an annotated `vX.Y.Z` tag runs `.github/workflows/release.yml`, which
publishes the image and creates the GitHub Release.

The container is the product. `cartwright-cli` (command `cartwright`) is the
thin launcher that pulls and runs a pinned image. It is not on PyPI; install it
from the checkout, in a virtualenv:

```bash
pip install ./cli
cartwright up --tag <version>
```

## Integrating

`INTEGRATION.md` maps the features, the API contract, how to plug in a payment
provider or lifecycle hook, and how to extend the core.

## License

Source-available under the **Business Source License 1.1** (BSL 1.1), with
**Apache 2.0** as the Change License. Non-production use is free; a single
storefront for an individual/single-brand merchant is free within the GMV and
order limits; agency/client deployment, hosted or multi-tenant SaaS, and
production above those limits need a commercial license.

- Terms: [`LICENSE`](LICENSE)
- Plain-language summary: [`LICENSING.md`](LICENSING.md)
- Commercial licensing: Uzair Malkani, biochem1981@gmail.com

This is not OSI open source until the Change Date (four years after each
version's first public availability under BSL), when that version converts to
Apache 2.0.
