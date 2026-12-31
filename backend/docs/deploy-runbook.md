# Deploy runbook

Settings live in the repo-root `.env` (never committed). The full key list is
`backend/.env.example` and `backend/.env.reference`. After editing `.env`, run
`docker compose up -d`: a restart does not reload it. When something is broken,
start with [runbook-incident-recovery.md](runbook-incident-recovery.md).

## Environments

`DJANGO_ENV` is `local`, `ci`, `staging` or `production`, and is required when
`DJANGO_DEBUG=false`. A non-debug boot also requires `DJANGO_SECRET_KEY`,
`DATABASE_URL`, `DJANGO_ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS`, and refuses
to start by name if one is missing. Compose builds `DATABASE_URL` from
`POSTGRES_*` unless you set it.

Staging is a separate deployment with its own database and secret key.

## Media

Uploads are written to `DJANGO_MEDIA_ROOT` (`/app/media`, the `media_data`
volume). `DJANGO_MEDIA_BACKEND` switches to another storage backend. The app
serves `/media/` itself; let the front proxy serve it where you can:

```nginx
location /media/ { alias /app/media/; expires 7d; }
```

## HTTPS and the front proxy

Compose turns on the HTTPS redirect and one year of HSTS. The proxy must
**overwrite** `X-Forwarded-Proto` on every request; `SECURE_PROXY_SSL_HEADER_NAME`
is the WSGI name (`HTTP_X_FORWARDED_PROTO`).

```nginx
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host              $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For   $remote_addr;
}
```

- Local HTTP: set `SECURE_SSL_REDIRECT=false` and `SECURE_HSTS_SECONDS=0`,
  or the browser locks you out of `http://localhost`.
- `SECURE_HSTS_INCLUDE_SUBDOMAINS` and `SECURE_HSTS_PRELOAD` are off. Preload is
  close to irreversible.
- Keep port 8000 on loopback only.

### Client IP behind Cloudflare

Chain: client → Cloudflare → nginx → gunicorn. Include
`backend/deploy/nginx/perfume-api.conf` in the backend `location` and keep
`NUM_PROXIES=2`. With the wrong count, rate limits key on the wrong address.
Check: one client bursting the coupon preview gets 429, a second does not.

### Firewall rules at the proxy

The app already rate-limits per account. Keep proxy limits looser (about 60
requests per minute per IP), or shared networks get blocked. At the proxy also:

- deny dotfiles, `*.bak`, `*.sql` and backup files;
- allow only the methods the API uses;
- match `client_max_body_size` to `MAX_UPLOAD_MB`;
- never cache `/health/`, errors or signed-in responses;
- run payload-inspection rules in detection mode first, excluding the Razorpay
  webhook and `/health/`;
- restrict `/admin/` by VPN or IP allow-list if you can.

## Capacity

Workers, threads and Celery concurrency are computed at boot from CPU, memory
and free database connections (`common/connection_budget.py`); the
`connection budget:` log line shows the result. Override with `GUNICORN_WORKERS`,
`GUNICORN_THREADS` and `CELERY_WORKER_CONCURRENCY` when the app cannot see the
real limit: extra replicas, a connection pooler, web and worker on different
machines, or other load under the same database role. Keep workers × threads +
Celery, over all replicas and doubled for a rolling release, within free
connections. With 10 or fewer free slots, stop the old release before starting
the new one.

Admission control (`ADMISSION_*`) sheds search first under load and keeps
payment requests. Its ceiling must stay below `GUNICORN_THREADS`, and it cannot
be enabled with one thread.

### Database connections and session timeouts

`CONN_MAX_AGE` is 60 s with health checks on (`DB_CONN_MAX_AGE`,
`DB_CONN_HEALTH_CHECKS`).

| Path | statement / lock timeout |
|---|---|
| Default | 5000 / 1000 ms (idle in transaction 60 s) |
| Catalogue reads | 1500 / 250 ms |
| Cart, shipping quote, auth | 3000 / 1000 ms |
| Checkout, payment, webhooks, admin orders, money tasks | 15000 / 3000 ms |

Override the defaults only as `?options=-c statement_timeout=…` on
`DATABASE_URL` (URL-encoded). A bare `?lock_timeout=` fails to connect.
Sessions last two weeks; access tokens 900 s and refresh tokens 7 days.

### Migrations and table locks

`manage.py migrate` uses a 200 ms lock timeout and retries. After 300 s stuck
it exits non-zero and the old release keeps serving; applied migrations stay
applied. End the blocking transaction (`pg_stat_activity`) and rerun. Drop an
`INVALID` index only if the output says its build is no longer running.

The variant backfill migration needs catalogue and variant edits paused while
`migrate` runs. A variant created mid-run can leave an extra `Default`; delete
it if nothing references it.

### Variant cutover (products 0031-0034)

Run `manage.py migrate` before the new code. Old code keeps working while it
runs and after a code rollback: variant photos stay in the `image` column, and
products keep their `price`/`stock` columns (frozen once a variant exists).
After a rollback, old code cannot delete a gallery photo that a variant uses.
0031 gives each product photo a gallery row; old code does not write one, so
pause catalogue writes until its last instance stops. 0031, 0033 and 0034
commit in small transactions, so after an interruption run `migrate` again.

Old code can still create products with no variant, and upload variant photos,
until its last instance stops. The new code will not sell a product with no
variant. Once the old instances are gone, and after every roll forward
following a code rollback, run `manage.py backfill_variants` (safe to repeat).
It gives each such product a `Default` variant from its legacy price and stock,
gives new product photos their gallery row, pools new variant photos and refreshes the catalogue price columns. A variant
whose legacy price is zero or negative is left unpriced and logged: set a price
to sell it.

Old code sells from a migrated product's variant rows, so stock stays correct
during the overlap. Orders it places for a still variant-less product are
captured against the product's own stock.

## Rate limits and Redis

Queued jobs use the bundled Redis with no setup. The web cache is separate:

| `REDIS_URL` in `.env` | Rate limits and login backoff | If Redis stops |
|---|---|---|
| unset | per web worker (limit × workers), lost on restart | store keeps serving |
| set | shared and survive web restarts | rate-limited requests fail |

A request that queues a job while Redis is down waits about 20 s. `/health/`
does not check Redis.

## Error tracking and uptime

A production or staging boot fails its system checks (`ops.E001`, `ops.E002`)
while `SENTRY_DSN` or `ALERT_RECIPIENTS` is empty. That stops `migrate`, the
release script and most management commands. Set both; do not use fake values.
`--skip-checks` bypasses it for one command.

```sh
docker compose run --rm -T backend python manage.py sentry_send_probe         # dry run
docker compose run --rm -T backend python manage.py sentry_send_probe --send  # then find it in Sentry
```

`GET /api/v1/admin/health/` shows `error_tracking_enabled` and
`alert_recipients_configured`.

- There is no local event cap. Set a rate limit on the Sentry client key, or
  lower `SENTRY_SAMPLE_RATE` (`NEXT_PUBLIC_SENTRY_SAMPLE_RATE` for the
  storefront) and scale alert thresholds to match.
- Database `OperationalError`s are not sent to Sentry. Monitor the database
  through `/health/`.

**Uptime monitor:** poll `https://<host>/health/` from outside this host, at
most once a minute, and treat any non-200 as down. Overload is watched
separately; see [monitoring](../../monitoring/README.md).

## Email delivery verification

A `smtp_configured: true` on the staff health page only means credentials are
set. Prove delivery after any SMTP, DNS or host change:

```sh
docker compose run --rm -T backend python manage.py email_send_probe          # dry run
docker compose run --rm -T backend python manage.py email_send_probe --send   # to ALERT_RECIPIENTS
```

Confirm the mail arrived (check spam), and that its `Authentication-Results`
shows `spf=pass`, `dkim=pass` and `dmarc=pass`.

- Publish SPF (your provider's include, ending `-all`), enable DKIM at the
  provider, and add DMARC starting at `p=none`.
- `DEFAULT_FROM_EMAIL` (default `EMAIL_HOST_USER`) must be on the signed
  domain; a mismatch is the usual cause of spam filing.
- `535` or `550` at send time: check the password and that the account may send
  for that domain.
- The store does not process bounces. Watch the provider's suppression list.

## Backups

```sh
BACKUP_DIR=/abs/backups ./scripts/backup.sh         # dump, manifest, prune
BACKUP_DIR=/abs/backups ./scripts/restore-drill.sh  # restore the newest and verify
```

Use the scripts: a bare `docker compose run … backup_db` writes inside a
throwaway container. `BACKUP_RETENTION` keeps the newest N dumps (default 7).
Only stamped `cartwright-*` dumps are pruned.

```cron
30 2 * * * cd /srv/cartwright-store && BACKUP_DIR=/srv/cartwright-store/backups ./scripts/backup.sh >> /var/log/cartwright-store-backup.log 2>&1
30 3 1 * * cd /srv/cartwright-store && BACKUP_DIR=/srv/cartwright-store/backups ./scripts/restore-drill.sh >> /var/log/cartwright-store-restore-drill.log 2>&1
```

Create the directory with `sudo install -d -m 700 -o <cron-user> <dir>`.
`BACKUP_TOPOLOGY` and `RESTORE_DRILL_TOPOLOGY` (`base`, `uat`, `auto`) pick the
compose layout.

**Not covered:** media files (back up the `media_data` volume) and off-server
copies. Dumps hold customer data, so copy them only to encrypted storage, for
example an `rclone crypt` remote, and keep its key off this host.

### Backup age alert

`ALERT_RECIPIENTS` get "Database backup is out of date" when the last successful
`backup_db` is older than 26 hours. Read the cron log and run `backup.sh`.
`BACKUP_ALERT_MAX_AGE_HOURS` changes the age; `0` turns it off (recreate the
worker). It says nothing about off-server copies.

## Non-production data

Production customer data stays in production: no dumps on laptops, staging, CI
or tickets. Use synthetic data:

```sh
DJANGO_ENV=local python manage.py seed_demo   # from backend/, refuses elsewhere
```

If only real data can reproduce a problem, get written approval from the privacy
and deployment owners first, sanitise inside production, review free text by
hand, and delete the copy afterwards. Fields to remove are listed in
[retention.md](retention.md).

## Cash on delivery

Off by default. Set `COD_ENABLED=true` and run `docker compose up -d backend`.
`COD_MAX_ORDER_TOTAL` caps the order. Turning it off stops new COD orders only.
The gateway cannot refund COD; return that money outside the store.

Deliveries are recorded by the courier integration or by hand (below).

A courier scan on a COD order staff had not confirmed or shipped takes those
steps itself. A split order waits for every parcel, and only one parcel may
carry the cash: with two, none is recorded.

## Refunds at the gateway

Do not refund any amount before the store shows the order as paid. An early
refund can be booked before the payment is applied, so the order may still be
confirmed and its stock sold. See [held-payments.md](held-payments.md).

## Cash-on-delivery stock holds

A COD order holds its units until delivery, cancellation or refusal; nothing
cancels it automatically, so an abandoned one keeps stock unsellable. Find old
ones, then cancel those that will never ship:
`/admin/orders/order/?payment_method__exact=cod&payment_status__exact=cod_pending&status__in=pending,confirmed,shipped&o=1`

The `expire_reservations` sweep restores holds that lapsed before this rule,
for orders not yet delivered or cancelled.
`COD order <id> has no stock left` at ERROR means those units were resold:
restock or cancel that order.

### Running COD without a courier integration

Move the order to confirmed, then shipped. When the cash is in hand, mark it
delivered (order action, order form, grid, fulfil API or the parcel's status).
That records the cash as received, takes the units off stock and ends the hold,
once; there is no undo, so do not mark it before the money is collected.
A warning that stock was not taken means the count was already short: count the
shelf and adjust stock. The parcel form refuses delivered until the order is
shipped, and for a parcel that was returned undelivered. An error on saving
means nothing was recorded: try again. Orders marked delivered before this
behaviour stay `cod_pending`, with stock untouched.

Once the cash is recorded the order cannot be cancelled. Pay the customer back
directly. A customer with an account can also ask for a return within your
return window: approve it and mark it received. When the goods are back, add
them to stock under Products > Adjust stock (use the stock API for a product
with several variants).

A parcel refused after a courier exception leaves sellable stock
(`cod-qc:<tracking>` movement); add back what passes inspection with a stock
adjustment.

## Rolling back a bad release

Rolling back code does not roll back the database.

**Pending refunds.** Do not roll back to a version that books a refund before the
gateway reports it processed while any refund is pending: it counts them as
paid. This command must print `0` first:

```sh
docker compose exec backend python manage.py shell -v0 -c 'from orders.models import Refund; print(Refund.objects.filter(status="pending").count())'
```

For the same reason, during a deploy let every web and worker process finish
switching to the new version before you issue refunds.

| What the release did | Remedy |
|---|---|
| Broke code; its schema is fine | Roll back the code, then fix forward |
| Added schema the old code cannot work with | Reverse the migrations first, then roll back the code |
| Damaged data | Restore a backup ([incident runbook](runbook-incident-recovery.md) §3a) |

**Do not reverse** (fix forward, or restore a backup) if the `--plan` output:

- drops a column or table that has taken data since the release (reversing
  `AddField` or `CreateModel` deletes it);
- includes a `RunPython` or `RunSQL` with no reverse;
- touches `accounts`: reversing its newest migrations deletes staff API keys
  and pending sign-ups, and going back to `0004` or earlier also reverses
  catalogue migrations;
- reaches migrations that were applied before this release.

**Reverse migrations while the new release is still checked out and built.**
The old code does not have the new migration files, so `migrate` there cannot
undo them.

```sh
cd /srv/cartwright-store
git fetch --prune origin
git ls-tree --name-only <known-good-sha> backend/<app>/migrations/
# <previous>: the last numbered migration file listed, without .py
docker compose run --rm -T backend python manage.py migrate <app> <previous> --plan
docker compose stop backend worker beat
docker compose run --rm -T -e PGOPTIONS='-c statement_timeout=0' backend python manage.py migrate <app> <previous>
```

Repeat for each app the release added migrations to (`zero` if it had none
before). If a reversal fails, fix the cause and rerun it; to stay on the new
release instead, run `./scripts/release.sh` now, which migrates forward again.
Then, and for a code-only rollback:

```sh
git checkout --detach <known-good-sha>
./scripts/release.sh
```

On UAT, use `release-uat.sh`, and add
`-f docker-compose.yml -f compose.uat.yml` and `run --no-deps` above.

Afterwards check `/health/`, `docker compose ps`, the backend log and one real
checkout.

### While code older than 1.0.0 runs

The old code does not know the newer tables that point at users and products.
These deletes fail with a foreign key error:

- a user who has not verified their email, has ever had a staff API key, or has
  a saved admin preference (theme, setup guide, tips);
- a product that has a photo.

Deactivate the user, or take the product off sale, and delete after rolling
forward.

### After rolling forward from it

1. Run `backfill_variants` ([Variant cutover](#variant-cutover-products-0031-0034)).
2. Review the accounts deactivated and the staff API keys while the old code ran.
3. People who signed up on the old code cannot verify their email yet. Run:

   ```sh
   docker compose exec -T backend python manage.py shell -v0 -c '
   from importlib import import_module
   from django.apps import apps
   import_module("accounts.migrations.0008_backfill_pending_verification").backfill(apps, None)'
   ```

   It repeats the upgrade's own rule (signed up, never verified or signed in,
   never edited by staff) and is safe to run again. Each person can then use the
   link already sent to them, or, once it has expired, ask for a new one:
   `POST /api/v1/account/resend-verification/` with `{"email": "..."}`.

## Secret rotation

Secrets live in the host's `.env` (mode 600), GitHub Actions secrets and each
provider's console. Create the new credential, switch, verify, then revoke the
old one.

| Secret | When | How |
|---|---|---|
| `DJANGO_SECRET_KEY` | Quarterly or on exposure | Logs everyone out and voids all tokens. Announce it |
| `TOTP_ENCRYPTION_KEY` | On exposure | [Incident runbook](runbook-incident-recovery.md) §3d only |
| Database password | Quarterly | `ALTER ROLE` in `db`, update `.env`, run `release.sh` |
| Razorpay keys | Quarterly or on offboarding | New pair, release, one real checkout, revoke old |
| SMTP password | Every 6 months | Update `.env`, `docker compose up -d`, then `email_send_probe --send` |
| `SENTRY_DSN` | When needed | Update `.env`, `docker compose up -d` |
| Deploy SSH key | On offboarding | Add new public key, replace `DEPLOY_SSH_KEY`, deploy once, remove old |

If a secret reached a commit or a ticket, rotate it first. Rewriting history
does not un-leak it.
