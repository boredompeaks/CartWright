# Runbook: incident response and recovery

Run every command from the repository root on the deploy host. `dj` means:

```sh
dj() { docker compose exec backend python manage.py "$@"; }
```

With `SENTRY_DSN` or `ALERT_RECIPIENTS` unset, a production command stops with
`SystemCheckError` (`ops.E001`/`ops.E002`). Mid-incident, add `--skip-checks`,
then fix the setting.

## 0. Backup and restore drill

```sh
BACKUP_DIR=/abs/backups ./scripts/backup.sh         # dump + manifest
BACKUP_DIR=/abs/backups ./scripts/restore-drill.sh  # prove the newest dump restores
```

The drill restores into a throwaway `restore_drill_verify_*` database, compares
row counts and foreign keys with `<dump>.manifest.json`, then drops it. Exit 0
means the dump is usable. Keep each dump and its manifest together.

`restore_drill` without `--from-backup` is a CI rehearsal. It refuses to run
against the store's own database.

## 1. Detection

| Signal | First move |
|---|---|
| `GET /health/` returns 503 | Read the failing check. `database: false` is a database incident |
| Payment failure or signature alerts, `payment.signature_rejected` audit rows | Check the gateway dashboard before touching data |
| Admin security alert | `/admin/audit-log/`, then §2 and §5 |
| Money taken, order not fulfilled | [held-payments.md](held-payments.md) |
| "Order exists but customer says they never got it" | §3b |

Alerts go to `ALERT_RECIPIENTS`, are rate-limited and best-effort. Silence does
not mean healthy: check `/health/`. Business counters are on
`GET /api/v1/admin/health/` (needs `reports.read`).

### Server is choking

`/health/` shows `load` (`ok`, `busy`, `overloaded`) and stays 200 for load.
`/api/v1/admin/health/` lists `pressure.reasons` for the last 60 s.

| Reason | First move |
|---|---|
| `shedding <class> requests` | Find what made requests slow. Raising limits only moves the queue to the database |
| `<name> breaker open` | Find the slow query |
| `lock timeouts rising` | `pg_stat_activity` + `pg_blocking_pids`; stop the blocking job or migration |
| `statement timeouts rising` | Stop or reschedule long reports; check for a missing index |
| `database connections failing`, `connections N% used` | Stop bulk and admin jobs. Do not add workers |
| `deadlock retries exhausted` | Check the order or payment named in the ERROR log |

`shedding catalogue_search requests` alone is by design: cart and checkout are
being protected. If waiting searches still tie up threads, set
`ADMISSION_SEARCH_WAIT_MS=0`, restart web, and unset it afterwards.

Raw metrics:
`docker compose exec backend python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:9808').read().decode())"`.
`cartwright_backlog_waiting` counts recorded refunds that cannot be booked yet;
look them up in the payment events admin.

## 2. Triage (read only)

1. `curl -s <store-url>/health/`
2. `dj showmigrations`. Unapplied migrations mean the database is behind the
   code. Rehearse on a restored copy before migrating.
3. Read the order (`/admin/orders/order/?q=<order number>`) and its status
   history (`/admin/orders/orderstatusevent/?q=<order number>`). Open the order
   and note the id in its address (`/admin/orders/order/<id>/change/`). Then read
   `/admin/audit-log/?date=YYYY-MM-DD` (also `actor=<username>` or
   `type=<event type>`). It has no order filter and names an order as
   `Order #<id>`, not by order number. An entry made by a web request shows
   `Request <request id>` under Details;
   `docker compose logs backend | grep <request id>` finds what that request
   logged.
4. Orders that took money but never settled:
   `dj shell -c 'from orders.models import Order; print(list(Order.objects.filter(razorpay_payment_id__isnull=False, status="pending").values_list("order_number", flat=True)))'`
5. Compare the gateway with the store (last 24 h by default, or `--since` and
   `--until`): `dj reconcile_payments`
6. Classify: **data loss** → §3a. **Money moved, state did not** → §3b.
   **Code or infrastructure fault** → §5, no data edits.

## 3. Recovery

### 3a. Restore from a backup

Restore into a new database. Never drop the current one.

1. Stop writes: `docker compose stop backend worker beat`
2. Back up the current state (§0), so you can compare. Add
   `BACKUP_RETENTION=1000` so this run prunes nothing you may need.

   **If the database itself is gone** (dropped, or the `db` volume lost), there
   is nothing to back up. Create an empty one instead, owned by the store's
   database user, because step 3 connects through it:

   ```sh
   docker compose up -d --wait db
   docker compose exec -T db sh -c 'createdb -U "$POSTGRES_USER" -O "$POSTGRES_USER" "$POSTGRES_DB"'
   ```

   "already exists" means `db` made it itself on an empty volume: carry on.
   This is for the bundled `db` service. On UAT, create the database named in
   `DATABASE_URL` on `cartwright-pg`.
3. Restore with the backend image (the `db` container's older `pg_restore` may
   not read these dumps), as the owner of the backup directory: the dumps are
   readable by that user only. Do not loosen their permissions.

   ```sh
   db=restored_$(date -u +%Y%m%d%H%M%S); echo "$db"
   docker compose run --rm -T --user "$(stat -c '%u:%g' /abs/backups)" \
     -v /abs/backups:/backups -e RESTORE_DB="$db" backend sh -c \
     'createdb --maintenance-db="$DATABASE_URL" "$RESTORE_DB" &&
      pg_restore --no-owner --no-privileges -d "${DATABASE_URL%/*}/$RESTORE_DB" /backups/cartwright-<stamp>.dump'
   ```

   Pick the `<stamp>` from before the incident: step 2's dump, if you took one,
   is now the newest. Each attempt creates a new database, so after a failure rerun the whole
   block. Drop the leftovers once the incident is closed.

4. Set `POSTGRES_DB` in `.env` to the name step 3 printed (or edit the database
   name in `DATABASE_URL` if you set it). If the dump predates a key rotation,
   also set the old `TOTP_ENCRYPTION_KEY`.
5. `bash scripts/release.sh`: it migrates the restored database before it starts
   the app and workers, so do not run `up -d` first. Then `dj check` and
   `/health/`.

   UAT (`compose.uat.yml`): in step 3 use
   `docker compose -f docker-compose.yml -f compose.uat.yml run --no-deps ...`;
   in step 4 edit `DATABASE_URL`; in step 5 run `bash scripts/release-uat.sh`
   instead.
6. Check the newest order, the customer count and the last audit event against
   what you expect, then reconcile (§3b).

### 3b. Payments and orders

- Held or uncaptured money: follow [held-payments.md](held-payments.md).
- Recorded gateway events not yet applied (the worker normally does this):
  `dj drain_recorded_captures`, `dj drain_recorded_refunds`,
  `dj heal_stranded_captures`.
- A paid order cannot be cancelled. Refund it from the admin ("Issue a refund
  for the selected order").
- After refunding a sold order: adjust stock in the products admin, and if the
  coupon had a usage limit, raise it by one (`marketing` or `admin`).
- Two payable orders for one cart: keep the one with the payment, refund the
  other.

**Captures refused with no order.** `payment.captured` events with outcome
`refused` and no order are never applied automatically, and are purged after
30 days (`PAYMENT_EVENT_RETENTION_DAYS`). List them:

```sh
dj shell -c 'from orders.models import PaymentEvent as E; print(*E.objects.filter(event_type="payment.captured", outcome="refused", order=None).values_list("created_at", "gateway_payment_id", "amount"), sep="\n")'
```

If an order carries the payment id and is paid, do nothing. Otherwise, if the
gateway dashboard shows it captured and it belongs to this store, cancel any
unpaid order holding its gateway order id (`gateway_order_id` in the
`payment.order_not_found` audit row), then refund it on the dashboard. Treat a
`recorded` capture whose order never appears the same way; no alert is sent.

Never edit order status or payment columns in SQL, and never delete status or
audit events.

### 3d. Rotate `TOTP_ENCRYPTION_KEY`

There is one key and no key id. Changing the variable alone locks out every
MFA user. Use the command. Do **not** migrate `accounts` backwards to rotate:
it also reverses catalogue migrations and deletes tables and columns.

1. `docker compose stop backend worker beat`, then take a backup (§0). It is
   readable only with the old key.
2. Generate the new key in your secret store:
   `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
3. With the old key still in `.env`, dry run, then apply:

   ```sh
   export TOTP_ROTATION_OLD_KEY=... TOTP_ROTATION_NEW_KEY=...
   rot() { docker compose run --rm -T -e TOTP_ROTATION_OLD_KEY -e TOTP_ROTATION_NEW_KEY backend python manage.py rotate_totp_encryption_key "$@"; }
   rot          # corrupt and failed must be 0
   rot --apply
   ```

4. Put the new key in `.env` and run `docker compose up -d`.
5. Every secret must decrypt (an error means a row is still on another key):
   `dj shell -c 'from accounts.models import TOTPDevice; [d.secret for d in TOTPDevice.objects.all()]; print("ok")'`
6. One existing user signs in with their authenticator.

To undo, swap the two rotation variables, apply again, and restore the old key.
Keep the old key until the last backup made with it expires.

**If the key leaked,** rotating does not protect secrets already copied. Also
have every enrolled user, privileged ones first, set up MFA again, and escalate.

**Upgrading a pre-rename deployment** (rows encrypted under the
`perfume-store` derived-key label): with writes stopped, run
`docker compose run --rm -T backend python manage.py transition_totp_key_label`,
check `corrupt=0`, then run it again with `--apply`.

### 3e. Staff account locked after wrong MFA codes

It unlocks after 15 minutes. To unlock now:

```sh
dj shell -c 'from accounts.models import TOTPDevice; TOTPDevice.objects.filter(user__username="NAME").update(failed_attempts=0, locked_until=None)'
```

If the owner cannot explain the `auth.mfa_locked` event, reset their password
first.

### 3f. Lost or stolen phone

Staff: "Reset MFA" on their user page in the admin. Superuser:
`enroll_superuser_mfa <username> --reset`. Both end sessions and API keys;
access tokens already issued work until they expire (15 minutes by default).
If the password may be known to someone else, change it first.

## 4. Close the incident

1. `/health/` shows `status: ok`.
2. Affected orders: status, payment reference and history agree.
3. Every write you made is in the audit log or your ticket.
4. Gateway totals match store totals for the window; stock and coupons match.
5. Add a test that would have caught it.

## 5. Escalation

| Situation | Who |
|---|---|
| Breach or leaked credential | Security owner, now. Rotate the secret |
| Money that cannot be reconciled, or any refund | Finance owner and gateway support. Never delete the order |
| Migration or schema fault | Owner of that app. Rehearse on a restored copy |
| Restore drill fails | Deployment owner. Treat the backups as unusable |
