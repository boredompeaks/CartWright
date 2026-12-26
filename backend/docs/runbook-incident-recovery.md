# Runbook — incident response and recovery

Owner: on-call engineer. Scope: this store's Django backend (`backend/`).

This runbook documents what the code **already enforces**, so an operator
acts on the shipped contract instead of inventing one under pressure. Every
step names the file that pins it. Where something is deliberately manual
(there is no refund flow), that is stated as a decision, not a gap to be
worked around.

Related: `docs/vulnerabilities.md` (V-03 = no refund flow),
`docs/architecture.md`, `docs/conventions.md`, `docs/test-gaps.md`.

---

## 0. The restore drill (run this first, and on every release)

```bash
# 1. what would it do? reads settings only, writes nothing, always exit 0
venv\Scripts\python manage.py restore_drill --dry-run

# 2. the rehearsal: dump -> migrate an empty throwaway database -> load ->
#    compare per-model row counts. exit 0 = the backup format round-trips.
venv\Scripts\python manage.py restore_drill

# 3. the fixture rehearsal's failure path, for CI (proves a bad restore is
#    reported, not passed)
venv\Scripts\python manage.py restore_drill --simulate-failure   # exits 1

# 4. THE REAL DRILL: restore an actual backup artifact and verify it against
#    the manifest backup_db wrote beside it (row counts per table + every
#    foreign key). exit 0 = this file is a usable backup.
venv\Scripts\python manage.py restore_drill --from-backup <BACKUP_DIR>/cartwright-<stamp>.dump

# 4b. the same plan without creating a database: reads the dump and its
#     manifest (including the content hash), writes nothing.
venv\Scripts\python manage.py restore_drill --from-backup <BACKUP_DIR>/cartwright-<stamp>.dump --dry-run

# 4c. the real drill's failure path: delete one row from the restored copy
#     after pg_restore, so the comparison must fail. A parent table is not
#     attempted while a child still references it. exit 1.
venv\Scripts\python manage.py restore_drill --from-backup <BACKUP_DIR>/cartwright-<stamp>.dump --simulate-failure
```

The deploy host runs step 4 monthly via `scripts/restore-drill.sh`; see
`docs/deploy-runbook.md` ("Monthly verification").

Steps 1-3 rehearse Django's *serialisation* round-trip: they load a `dumpdata`
snapshot into a throwaway database. They cannot tell you whether the file
`backup_db` wrote is intact, because they never open it. Step 4 does: it runs
`pg_restore` on the real artifact into an ephemeral database the command
**creates and drops**, then compares every table against the row counts and
foreign keys recorded in `<dump>.manifest.json` at backup time. It also confirms
each foreign key constraint exists in the restore: row data can satisfy a
constraint the restore never recreated, so a data-only check would pass a
restore that lost one. A truncated archive, a dump taken from the wrong
database, or a restore that silently dropped rows all fail it with a non-zero
exit. `--keep-target` leaves the
ephemeral database in place after a failure for inspection; the name is
printed and it is always dropped after a pass. The manifest is read from the
dump's own snapshot (`pg_dump --snapshot` on PostgreSQL, the copied file on
sqlite), so a write committed while the dump runs cannot make a good backup
look short. On PostgreSQL, the manifest reads run first inside the exporting
transaction, so their table locks are held through `pg_dump`: a schema rewrite
cannot slip between the dump and the counts. `pg_dump`'s native
`--lock-wait-timeout=1000` bounds the wait when a migration is already queued,
and the exporting transaction sets the same one-second bound for its manifest
reads, so the backup fails and publishes nothing instead of hanging. The
one-second bound also keeps a queued migration from stalling checkout writes
behind the dump for a long timeout. The manifest names the artifact it describes and records its
SHA-256, so a stale manifest cannot supply the expectations; renaming a dump
is safe when its manifest is renamed with it, because the content hash still
matches.

`--simulate-failure` deletes from a table no restored foreign key references
first. If PostgreSQL still rejects a candidate, that rejected statement is
rolled back on its own and the next candidate is tried; if no row can be
removed at all, the drill fails instead of reporting a pass.

Safety contract (`ops/management/commands/restore_drill.py`, pinned by
`tests/test_restore_drill.py` and `tests/test_restore_drill_backup.py`):

- it **refuses** any target that is not an in-memory database, not a file
  under the OS temp directory, and not the configured production database;
  the refusal happens before a single query and exits non-zero;
- the source is only ever **read** (`dumpdata`) — no `flush`, no `DROP`, no
  `migrate` against it;
- every write lands in a temp directory the command creates and deletes,
  including on the failure path;
- the restored database is reached through a scratch connection alias that is
  registered on the connection handler's thread-local store only, so it
  cannot outlive the command or be resolved by anything else;
- `--from-backup` restores only into a database whose name starts with
  `restore_drill_verify_`, which it creates itself, so it cannot overwrite a
  real one; the connection travels in libpq `PG*` variables, never on a
  command line or in a log;
- the ephemeral target is dropped on every exit path, including an interrupt;
  a failed `dropdb` fails the drill instead of printing a pass;
- a verification that cannot be computed — a missing manifest, a table the
  manifest names but the restore lacks, an archive that is not pg_dump custom
  format — fails the drill instead of being skipped, because a skipped check
  reads exactly like a pass.

A passing drill does **not** prove your backups are complete — it proves the
mechanism round-trips. Taking an actual backup is `manage.py backup_db`
(`ops/management/commands/backup_db.py`), whose retention/volume/schedule
story is in `docs/deploy-runbook.md` ("Backups") — the S22 concern this section
used to defer to is now built. §3a below is how you consume one of those dumps.

---

## 1. Detection

| Signal | Where it shows up | First move |
|---|---|---|
| Health probe degraded (non-`ok`, HTTP 503) | `GET /health/` (`ops/views.py`, `health` view; checks from `ops.services.get_health`) — the public body carries only `database`, `media_writable`, `shipping_configured` and the bool `notification_outbox_healthy` (the Q-S2/F2 split, extended by #110 S2) | read the failing check name; `database: false` is a DB incident. The business counters, ages and configuration modes that used to ride this body (`smtp_configured`, `razorpay_mode`, pending-order/cart/stock counts, notification dead/backoff/expired counts) moved to the staff endpoint `GET /api/v1/admin/health/` behind `reports.read` (same capability as the dashboard) |
| Payment failures spiking | `ops.alerts.notify_payment_failure_spike` (mail to `ALERT_RECIPIENTS`, one per `ALERT_COOLDOWN_SECONDS`) + audit rows `payment.signature_rejected` | check the gateway dashboard before touching data |
| Stock-out / low-stock alert | `ops.alerts.notify_out_of_stock` / `notify_low_stock` | usually a symptom, not the incident |
| Suspicious admin activity | `ops.alerts.notify_security_change` + audit log `/admin/audit-log/` | §2 triage, then §4 escalation |
| "Order exists but customer says they never got it" | support ticket | §3 manual reconciliation |

Every alert is best-effort and deduplicated by cooldown: a failing alert path
can never block the operation that triggered it. Absence of an alert is not
evidence of health — `GET /health/` is the authority.

### Server is choking: what to look at

`GET /health/` carries `load` (`ok`, `busy`, `overloaded`); it never turns the
probe into a 503. `GET /api/v1/admin/health/` gives `pressure.reasons`, merged
over the web workers for the last 60 s. A state rises at once and falls after
60 s of calm. Trends are in the Grafana "App ..." panels.

| Reason | Look at | First move |
|---|---|---|
| `shedding <class> requests` | shed and p99 panels | find what made requests slow; raising limits only moves the queue into the database |
| `<name> breaker open` | database timeouts, slow queries | the breaker is protecting the database; fix the query |
| `lock timeouts rising` | `pg_stat_activity` + `pg_blocking_pids`; recent bulk price/stock update or migration | stop the blocker |
| `statement timeouts rising` | long reports, autovacuum, missing index | stop or reschedule the long work |
| `database connections failing`, `connections N% used` | `pg_stat_activity` by `application_name`/`state` | stop bulk and admin jobs; do not add workers |
| `deadlock retries exhausted` | Postgres log (deadlock detail) | check the order or payment named in the ERROR log |

Search is shed first by design: `shedding catalogue_search requests` alone
means cart and checkout are being kept. If waiting searches still tie up
threads, set `ADMISSION_SEARCH_WAIT_MS=0` and restart web; a search that finds
no slot is then refused at once. Unset it afterwards.

Raw values are on the unpublished listener, from inside the container:
`docker compose exec backend python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9808').read().decode())"`.
`cartwright_backlog_waiting` counts recorded refunds that no drain can book yet
(unknown payment or unusable reference). They never page; look them up in the
payment events admin.

## 2. Triage (first 15 minutes, no writes)

1. `GET /health/` — which check is red, and is the database reachable? (The
   public body is deploy-relevant checks only; the full payload — SMTP,
   Razorpay mode, order/cart/stock counters — needs `GET /api/v1/admin/health/`
   with `reports.read`.)
2. `manage.py showmigrations` — pending migrations mean the schema on disk is
   behind the code; do **not** run `migrate` on an incident's database
   without a restore rehearsal (§0) and a second pair of eyes.
3. Read, do not write:
   - `/admin/audit-log/` — filter by `request_id` or by the order number.
     The trail is append-only; entries carry actor, target and before/after.
   - `OrderStatusEvent` rows for the order (`/admin/orders/<id>/`) — the
     lifecycle trail is separate from the audit log and never editable.
   - `manage.py shell` read-only queries, e.g.
     `Order.objects.filter(razorpay_payment_id__isnull=False, status="pending")`
     — orders that took money but never settled.
4. Decide which of the three situations you are in:
   - **A. data loss** (rows missing, wrong values) → §3 restore;
   - **B. money moved but state did not** → §3 manual reconciliation;
   - **C. code/infra defect** → §5 escalation, no data edits.

## 3. Recovery procedures

### 3a. Restore from a snapshot

0. Pick the dump: `ls -1t <BACKUP_DIR>/cartwright-*.dump` — the schedule keeps the
   newest `BACKUP_RETENTION` of them (deploy runbook, "Backups"). `backup_db`
   writes PostgreSQL dumps in pg_dump's **custom** format, so they restore with
   `pg_restore` (the plain-SQL `psql` route does not apply):
   `pg_restore --no-owner --no-privileges -d <fresh-database> <dump>`. A
   `.sqlite3` dump from the same command is a complete sqlite file: copy it
   into place as the database file while the app is stopped.
1. Stop writes (read-only maintenance mode / scale the web tier to zero). A
   restore over a live database produces two divergent histories.
2. Take a copy of the CURRENT database first — you need it to diff against.
3. Restore into a **fresh** database file/instance; never `DROP` in place.
4. Verify with the drill's own measure, model by model, before pointing
   traffic at it:
   - per-model row counts vs the snapshot;
   - the newest `Order.created_at` vs the expected last order;
   - `auth_user` count vs the expected customer count;
   - the last `AuditEvent` timestamp (the trail must not be *ahead* of the
     data it describes).
5. If the dump was taken before a key rotation (§3d), run the restored
   instance under the OLD `TOTP_ENCRYPTION_KEY` that encrypted its rows,
   not the new key — under the new key its TOTP rows raise
   `FieldDecryptionError` (§3d). Re-point `DATABASE_URL`,
   `manage.py check`, then `GET /health/`.
6. Re-open writes, then reconcile: §3b.

### 3b. Manual reconciliation — the contract that already exists

There is **no refund flow** (V-03). Cancelling an order that has taken money
is deliberately impossible in code, not merely discouraged:

- `orders/state.py:30` — `ALLOWED_TRANSITIONS` gives `pending -> {confirmed,
  cancelled}` and no edge out of a paid state; the comment states
  reconciliation is manual by design.
- `orders/admin.py` (`save_model`, and the bulk `cancel_pending` action) —
  an illegal edge aborts the save, the status is left unchanged, and the
  operator is told *"Cancelling a paid order needs a refund — reconcile
  manually."* / *"paid orders cannot be cancelled (no refund flow; reconcile
  manually)."*
- `orders/views.py` `admin_order_cancel` — the JSON twin answers the same
  situation with HTTP 409 and the same wording. Both surfaces refuse; neither
  can be talked into a silent edit.

**Therefore, for a paid order, reconcile outside the application:**

1. Record the truth first: order id, `razorpay_order_id`,
   `razorpay_payment_id`, amount, customer, and the reason (duplicate
   charge, fraud, out-of-stock, goodwill).
2. Refund/chargeback **at the gateway**, out of band. The store has no refund
   API — the gateway dashboard (or its API with a separate credential) is the
   system of record for money movement.
3. Record the outcome **through the surface that keeps the trail**, never with
   raw SQL: the order's admin change form is the only surface that can carry a
   payment reference or a refund note, and it enforces the state machine,
   re-derives `fulfilment_status`, and commits the transition plus its
   `OrderStatusEvent` in one transaction (`orders/admin.py` `save_model`).
   The JSON seam (`/api/admin/orders/<id>/fulfill/`, `/cancel/`) is
   deliberately narrower — it performs machine edges only and refuses
   everything else with a 409 — so it is not a reconciliation tool.
4. If the order must be voided rather than fulfilled, leave the status where
   the machine allows it and record the refund in the ticket: the trail must
   show what happened, even when the machine cannot express it.
5. Reconcile stock deliberately: `StockReservation` holds are released by the
   cancel paths; a paid order that is refunded does not auto-return stock, so
   adjust it through the inventory surface (`products` admin / stock-adjustment
   action) so the `StockMovement` trail records it.
6. Coupon usage: `Coupon.used_count` is incremented at payment verification.
   A refunded order's increment is **not** undone automatically — correct it
   deliberately and note it in the ticket.
7. Free capacity back to the customer through a manual goodwill order or an
   external credit; a new order is the only thing this store can create.

What you must never do: edit `Order.status` or payment columns with direct SQL
(bypasses `transition_allowed`, the preconditions and the audit rows), or
delete an `OrderStatusEvent`/`AuditEvent` row (both are append-only by
construction, and the admin refuses even the superuser).

**Captures refused because no order was known.** Before captures could wait
for their order, one that arrived early was refused for good. Such rows are
payment events with outcome `refused` and no order; each has a
`payment.order_not_found` audit row carrying `gateway_order_id` and
`gateway_payment_id`. The purge deletes payment events after 30 days
(`PAYMENT_EVENT_RETENTION_DAYS`), so list them soon after deploying:

```sh
docker compose exec backend python manage.py shell -c 'from orders.models import PaymentEvent as E; print(*E.objects.filter(event_type="payment.captured", outcome="refused", order=None).values_list("created_at", "gateway_payment_id", "amount"), sep="\n")'
```

For each, first look for an order carrying that payment id: if it is paid, the
browser callback applied it and there is nothing to do. Otherwise open the
payment in the gateway dashboard. If it is still captured and belongs to this
store (another store may share the account), refund it there and cancel any
unpaid order holding that gateway order id. Nothing applies these rows
automatically. A capture still waiting (outcome `recorded`, no order) whose
order never appears is handled the same way; no alert is sent for it.

### 3c. Duplicate charge / replayed checkout

Checkout is protected by the SPEC-21-1 pending-order fingerprint guard and the
SPEC-9-01 `Idempotency-Key` replay layer (`orders/views.py`), so a refresh or
a double submit collapses onto one order rather than minting a second charge
target. `backend/tests/test_checkout_refresh.py` pins the server-side half. If
you *see* two payable orders for one cart, treat it as an incident: capture
both ids, keep the one with the payment intent, refund the other per §3b.

### 3d. Rotating `TOTP_ENCRYPTION_KEY` (`EncryptedCharField`)

Three facts decide this procedure; do not improvise past them:

- **Single key, no key id.** `common/fields.py` `get_fernet()` builds one
  Fernet from `settings.TOTP_ENCRYPTION_KEY` (`config/settings.py`
  `_totp_encryption_key`); there is no `MultiFernet` and no key identifier in
  a token. Swapping the env var alone bricks every token row: reads raise
  `FieldDecryptionError` (`common/fields.py` `from_db_value`), so mandatory-MFA
  staff logins lock out. Never swap first and fix up later.
- **One field today.** The only production consumer is
  `accounts.TOTPDevice.secret` (`accounts/models.py:31`,
  `LegacyTolerantEncryptedCharField` — strict for token-shaped values). No
  other model field uses `EncryptedCharField`. If a second field is ever
  added it inherits this same key and this procedure would **not** cover it —
  stop and extend the procedure before rotating.
- **Prefer `manage.py rotate_totp_encryption_key`** (dry-run default; `--apply`
  writes; old/new keys via `TOTP_ROTATION_OLD_KEY`/`TOTP_ROTATION_NEW_KEY` env
  only, per-row and resumable), then Verification below. **After a successful
  `--apply`, set `TOTP_ENCRYPTION_KEY` to the NEW key in the repo-root `.env`
  and restart backend/worker/beat before Verification** — Precondition 4
  deliberately leaves the OLD key configured for the rotation itself, so until
  this step the rotated rows raise `FieldDecryptionError` under the
  still-configured old key; verification must run in a fresh process/shell on
  the new key. `manage.py backfill_totp_encryption`
  re-runs migration 0004's pass
  (`accounts/migrations/0004_totpdevice_secret_encrypted.py`
  `encrypt_existing_secrets`): it encrypts legacy plaintext, skips rows that
  decrypt under the current key, and **aborts on a token from a different
  key**. It cannot rotate old-key rows by itself; the migration-pair fallback
  below remains for emergencies.

**One-time label transition (history-rewrite deploy, #263).** The rewrite
renamed the derived-key label from `perfume-store/totp-encryption-key/v1:`
to `cartwright-store/totp-encryption-key/v1:`, so rows encrypted by the old
deployment under the old derived key raise `FieldDecryptionError` on the new
code until re-encrypted. Deploy step: scale web/worker/beat to zero first
(§3a step 1) and do not start new-code tiers yet — run the command from a
one-off container/shell, writes stopped, before reopening:
`manage.py transition_totp_key_label` (dry-run default), inspect the counts
(`transitioned`/`legacy` rows will move; `corrupt` must be 0 or those row
ids resolved first), then `manage.py transition_totp_key_label --apply`.
It tries the configured new key first, then the key derived from the
unchanged `SECRET_KEY` under the old label, writes per-row conditional
UPDATEs (resumable, rerun is a no-op), and records one
`auth.totp_label_transitioned` audit event per `--apply`. It covers
derived-key deployments with an unchanged `SECRET_KEY`; an explicit-key
deployment whose key changed uses `rotate_totp_encryption_key` instead.
Then run the Verification below. **Mark for deletion:** the old label lives
only as `_OLD_LABEL` in
`accounts/management/commands/transition_totp_key_label.py`, marked
TRANSITION-ONLY; delete that constant and command in a follow-up once this
transition is verified in production, after which no code decrypts
old-label rows.

**Preconditions**

1. Maintenance window announced; writes stopped (web and workers scaled to
   zero, as §3a step 1). A second pair of eyes on the shell.
2. Backup taken and drill-verified **before** anything is decrypted
   (`manage.py backup_db`, then §0 step 4). That backup holds old-key
   ciphertext — guard it as key material.
3. New key generated and staged in the secret store, never the repo or a log.
   `config/settings.py` names the generator in its boot error:
   `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
   A malformed value fails the boot by design — that is the check, keep it.
4. Old key still in env everywhere (backend, worker, beat all take the one
   repo-root `.env` variable, `docker-compose.yml`). Record the row count:
   `TOTPDevice.objects.count()` in `manage.py shell`.

**Warning:** `migrate accounts 0003` unapplies all later accounts migrations (plan shows `Undo Create model WishlistItem`
for `accounts.0005_wishlistitem`, dropping the wishlist table). Check `migrate --plan accounts 0003` first, take/confirm a dump,
and after rotation re-apply plain `migrate accounts`, verifying wishlist data is restored from the dump if dropped.

**Procedure**

1. Writes stopped. Snapshot re-verified (§0). No backup from this point until
   step 4 completes — a backup taken mid-procedure is either the pre-rotation
   state or plaintext.
2. Old key still configured: `manage.py migrate accounts 0003`. This runs
   0004's reverse (`decrypt_existing_secrets`). **Plaintext window starts:**
   restrict DB access, keep it short, do not leave it running unattended.
3. Set `TOTP_ENCRYPTION_KEY` to the new key in the repo-root `.env` (all
   tiers read the same variable). Start nothing yet.
4. `manage.py migrate accounts 0004` — re-encrypts every row under the new
   key. Then `manage.py backfill_totp_encryption` as the idempotent sweep for
   any legacy-plaintext row (its successful exit also proves no foreign-key
   token remains: its pre-scan aborts on one).

**Verification (before reopening writes)**

1. Counts equal the precondition count, and every row decrypts under the new
   key — in `manage.py shell`, assign, never print:
   `for d in TOTPDevice.objects.all(): _ = d.secret` (any old-key token raises
   `FieldDecryptionError` here, not at a user's login).
2. If the web tier is still scaled to zero, start it now — the login and
   enrollment below (and step 3's health check) need it; the
   `rotate_totp_encryption_key` path already restarted the tiers above.
   One existing user logs in with their authenticator (the secret value is
   unchanged; only its ciphertext moved), and one fresh enrollment completes:
   `POST /api/accounts/mfa/setup/` + confirm. `manage.py totp_code` is a
   DEBUG-only local helper and is **not** a production smoke test.
3. `GET /health/` → `status: ok` (§4). Only then reopen writes (restarting
   any tier not already restarted).

**Rollback.** Before step 4 (at 0003, rows plaintext): with the OLD key in
env — switch back to it first if step 3 already set the new key —
`manage.py migrate accounts 0004` re-encrypts under the old key.
After step 4 but before reopening, run the reverse pair in this order,
switching env between the commands: with `TOTP_ENCRYPTION_KEY` set to the
NEW key, `manage.py migrate accounts 0003` (decrypts under the new key);
then set it to the OLD key and run `manage.py migrate accounts 0004`
(re-encrypts under the old key). Do not set the old key until after the
first command (`migrate accounts 0003`). Restoring the precondition backup
(§3a) is the fallback; after reopening it would discard writes made under the new
key, so prefer the reverse pair. **Never** roll back by swapping env alone —
new-key tokens under the old key raise on every read.

If the forward rotation used `manage.py rotate_totp_encryption_key`, reverse
it with the same command and the rotation keys swapped —
`TOTP_ROTATION_OLD_KEY`=<new key>, `TOTP_ROTATION_NEW_KEY`=<old key>: rows
now under the new key classify as rotatable under the swapped old key and are
re-encrypted to the old key, while rows never rotated classify as already-new
under the swapped new key and stay put. Check the dry-run counts first, run
`--apply`, then restore `TOTP_ENCRYPTION_KEY` to the OLD key and restart
before verifying (the mirror of the forward env step above). The 0003/0004
pair remains a valid fallback for a command rotation only in this order:
`TOTP_ENCRYPTION_KEY`=<new key> → `migrate accounts 0003` (decrypts under the
configured new key) → `TOTP_ENCRYPTION_KEY`=<old key> →
`migrate accounts 0004` (re-encrypts under the old key).

**Key custody after rotation.** Retire the old key from env, but keep it in
the secret store until the last pre-rotation backup expires
(`BACKUP_RETENTION`, deploy runbook "Backups"): restoring such a backup
without it yields rows no configured key can decrypt.

**Suspected key compromise.** Rotating the key protects the column from
now on; it does not uncompromise the secrets. Anyone who held the old key
plus any ciphertext copy (backup, replica, dump) can still decrypt that
copy, and re-encryption does not change the authenticator secrets
themselves. So: escalate per §5, rotate per above, **and** have every
enrolled (at minimum every privileged) user re-enroll — `mfa/setup/` always
mints a fresh secret and clears `trusted_until`/`last_used_counter`, with
confirm re-enabling the factor. There is no bulk force-reset command, and
`TOTPDeviceAdmin` is deliberately read-only (`accounts/admin.py`), so this
step is per-user and coordinated out of band. That tooling gap is recorded
here, not worked around with raw SQL.

### 3e. Staff account locked after wrong MFA codes

The lock lifts by itself after 15 minutes; prefer waiting. To lift it sooner,
from `manage shell`:

```python
TOTPDevice.objects.filter(user__username="<name>").update(failed_attempts=0, locked_until=None)
```

(`from accounts.models import TOTPDevice`.) An `auth.mfa_locked` audit event the
account owner cannot explain means their password or session is in other hands:
reset the password first.

## 4. Verification (before declaring the incident closed)

1. `GET /health/` → `status: ok`.
2. The order in question: status, payment reference, timestamps and the
   `OrderStatusEvent` trail read consistently in `/admin/orders/<id>/`.
3. Audit log contains an entry for every write you made, with the right actor.
4. Money reconciles: gateway dashboard total vs the store's order totals for
   the affected window.
5. Stock and coupon counters match the physical/gateway truth.
6. The regression is written down as a test — an incident that ships no pin
   will recur.

## 5. Escalation

| Situation | Escalate to |
|---|---|
| Suspected data breach or credential exposure | security owner immediately; rotate the affected secret, then §3a |
| Money movement that cannot be reconciled | finance owner + gateway support; freeze the affected order (do not delete) |
| Schema/migration problem | the section owner for that app; rehearse the migration on a restored copy first |
| Restore drill failing | deployment owner — the backup format itself is suspect |
| Anything requiring a refund | finance owner. Engineering does not authorise money movement |
