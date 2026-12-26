# Release gate — six promotion conditions (#122)

Record of the six minimum conditions in #122. C2-C5 are read at `main`
`66d1a464`; C1 and C6 still describe `3fc5ed0` except where noted. The "CI run"
below is backend-tests run `51799278713` on `66d1a464` (PostgreSQL and lint
green, 5921 tests, 97.50% coverage). This file records evidence status only; it does not
change, soften, or close any condition — the owner decides gate criteria.
`MET` means the falsifiable check passes on in-tree evidence at that commit.
`NOT-MET` names the exact missing proof/block. Promotion stays blocked while
any condition is `NOT-MET`. This is distinct from the CI `release gate` job in
`.github/workflows/deploy.yml` (backend-tests + secret-scan on one commit).

| # | Condition (#122 summary) | Status |
|---|---|---|
| 1 | Close catalogue-to-order authority, reservation and compensation gaps | NOT-MET |
| 2 | Prevent admin-to-superuser escalation and encrypt MFA secrets | Proven for a fresh install; owner to call |
| 3 | Make checkout and payment deterministic | Met for the listed checks; owner to call |
| 4 | Operationalise recovery | Met for the listed checks; owner sign-off open |
| 5 | Prove rollout safety | NOT-MET |
| 6 | Re-run acceptance at this commit with corrected ledgers | NOT-MET |

## 1. Catalogue-to-order authority, reservation, compensation — NOT-MET

Falsifiable: variant price equals the price charged and the sku fulfilled;
two real concurrent buyers of one unit yield exactly one success; a
captured-but-refused payment reaches `refunded` with no manual step.

Evidence: variant authority #174 (`backend/orders/tests_variant_authority.py`
`test_charged_price_is_the_bought_variants_displayed_price`;
`VariantOversellRaceTests.test_last_unit_of_variant_b_produces_exactly_one_sale`),
multi-variant lines #198, available-to-sell at reservation #141
(`backend/tests/test_e2e_concurrency.py` `ReservationRaceTests` /
`CaptureRaceTests`), held captures bind for refund #162, held-not-fulfillable
#172. Block: #86 is still OPEN — compensation exists but is flag-gated OFF by
default (`PAYMENT_HELD_CAPTURE_AUTO_REFUND`, `backend/config/settings.py:607`,
pinned by `test_flag_default_is_false_and_env_name_is_pinned` in
`backend/orders/tests_held_auto_refund.py`, #193) and `reconcile_payments` is a
read-only detector. With the default flag, a captured-but-refused payment does
not reach `refunded` automatically. The manual route is
`backend/docs/held-payments.md`; accepting it in place of the automatic one is
the owner's call.

Owner sign-off:

Verify: `python backend/manage.py test tests.test_e2e_concurrency.ReservationRaceTests tests.test_e2e_concurrency.CaptureRaceTests orders.tests_variant_authority orders.tests_held_auto_refund`
(PostgreSQL leg required — the concurrency pins skip without it).
plus, with the flag set on a staging copy, one held capture settling to
`refunded` unattended (#86 acceptance).

## 2. Admin-to-superuser escalation, MFA secrets — proven for a fresh install

Falsifiable: a staff admin cannot reset or rewrite a superuser account; a
database dump does not divulge TOTP secrets; one TOTP code cannot be consumed
twice concurrently.

Evidence, all in the CI run: #133 (`backend/tests/test_superuser_takeover.py`
`test_full_five_step_takeover_chain_is_closed`,
`test_password_change_against_a_superuser_is_refused`), #143
(`backend/accounts/tests_totp_encryption.py`
`test_raw_column_never_holds_plaintext`,
`test_backfill_sweep_leaves_zero_plaintext_and_is_idempotent`), atomic
watermark #152 (`advance_watermark` in `backend/accounts/models.py`), key
rotation (`backend/accounts/tests_totp_key_rotation.py`
`test_apply_rotates_old_and_legacy_keeps_new_untouched`). Both release scripts
run `backfill_totp_encryption` straight after `migrate`
(`backend/tests/test_deployment_contract.py`
`test_totp_backfill_runs_after_migrate_fail_loud_in_both_release_scripts`).

Limit: a legacy plaintext row is still readable by design
(`test_legacy_plaintext_row_readable_and_verifies`), and reversing the
encryption migration writes plaintext, so the dump guarantee holds for installs
made through the release script. A fresh install has no legacy rows.

Owner sign-off:

Verify: `python backend/manage.py test tests.test_superuser_takeover.SuperuserTakeoverChainTests tests.test_deployment_contract.ReleaseScriptTests accounts.tests_totp_encryption accounts.tests_totp_key_rotation`

## 3. Checkout/payment determinism — met for the listed checks

Falsifiable: an idempotent concurrent loser replay/conflicts, never returns
500; provider amount, currency and status are confirmed before a sale commits
(never signature alone).

Evidence, all in the CI run: provider confirm
(`backend/orders/tests_provider_verify.py`
`test_mismatch_matrix_refuses_without_writes`,
`test_captured_success_commits_once_and_binds_payment_id`), webhook
amount/currency gate #179, deadlock retry #181, concurrent same-key checkout
commits one order (`backend/orders/tests_guest_claim.py`
`test_concurrent_same_key_guest_checkouts_commit_exactly_one_order`). Checkout
without an `Idempotency-Key` is refused 400 before any order work
(`backend/orders/test_idempotency.py`
`test_keyless_guest_checkout_is_refused_400_and_creates_no_order`;
`backend/orders/tests_guest_claim.py`
`test_concurrent_keyless_guest_checkouts_are_refused_and_commit_nothing`).

Owner sign-off:

Verify: `python backend/manage.py test orders.tests_provider_verify orders.tests_guest_claim orders.test_idempotency.GuestIdempotencyReplayTests`
(PostgreSQL leg required — the concurrency pins skip without it).

## 4. Recovery operations — met for the listed checks, owner sign-off open

Falsifiable: reconciliation and refund sweeping are scheduled; health degrades
when the async pipeline is dead; a backup restore is rehearsed.

Proven, in the CI run: the sweeps are on the beat schedule
(`backend/tests/test_scheduled_money_sweeps.py`), a stale outbox or drain
heartbeat degrades health (`backend/ops/tests.py`
`test_health_degraded_when_outbox_row_stale`), and the restore drill round-trips
a dump (`backend/tests/test_restore_drill.py`
`test_drill_round_trips_the_test_database_and_cleans_up`).

Proven on a local stack at `66d1a464` (web, worker, beat, PostgreSQL, Redis;
drain interval set to 10 s; empty outbox): 70 s after worker and beat were
stopped `/health/` answered 503 with `notification_outbox_healthy` false; 30 s
after they restarted it answered 200. There is no staging deployment.

Proven on a fresh local install of the install change (#425): three runs of
`scripts/backup.sh` keeping two dumps wrote each backup and pruned the older
ones;
`scripts/restore-drill.sh` passed on the newest (468 rows across 49 tables, 64
foreign keys, none dangling); and `pg_restore` of it into an empty database
matched the source's per-table row counts except one audit row, written after
the dump was taken.

The install change (#425) is merged with this record; owner sign-off is still open.

Owner sign-off:

Verify: `python backend/manage.py test tests.test_scheduled_money_sweeps.ExtraScheduleShapeTests tests.test_celery_scheduling.BeatScheduleShapeTests ops.tests tests.test_restore_drill.RestoreDrillSafetyTests`
plus, on a running stack: stop worker and beat with an empty outbox, see
`/health/` answer 503 after five drain intervals, restart them, see 200.

## 5. Rollout safety — NOT-MET

Falsifiable: the variant backfill and a duplicate preflight are rehearsed on a
data copy; a canary cohort and numeric rollback criteria exist and are wired.

Evidence: backfill migration #160 (`backend/products/migrations/0019_backfill_default_variants.py`;
`backend/tests/test_variant_migrations.py`
`test_backfill_rerun_reverse_and_reapply_are_idempotent`), generic rollback
text in `backend/docs/deploy-runbook.md`. Block: no canary/shadow
implementation exists (SC-4 in `backend/docs/spec-contracts.md` defines
cohorts but grep finds no implementation), no data-copy/duplicate-preflight
rehearsal artifact in-tree, and the deploy run at base `3fc5ed0` failed
(run `49055619550`, release job ssh exit 255).

Verify: rehearse `0019` + duplicate preflight on a production-data copy and
record the artifact here; canary cohort assignment test citing SC-4.3/SC-4.5;
green `deploy` run on the candidate commit.

### Proposed replacement for a self-hosted v1 (draft, not run)

v1 has no hosted deployment, no production data and no earlier release, so a
canary and a data copy have nothing to run on. Proposed check: an install and
upgrade rehearsal on a clean host, recorded here with the two commit SHAs.

1. Install the candidate by following the README only; no unapplied migration,
   `/health/` 200.
2. Create the owner, enrol MFA, sign in to `/admin/`, seed shipping.
3. Add a product and place an order with gateway test keys.
4. Back up and run the restore drill with the documented commands.
5. Upgrade: install an older `main` commit that has fewer migrations, add data,
   move to the candidate with `./scripts/release.sh`; the data is still there,
   `/health/` 200.
6. Roll back as in `backend/docs/deploy-runbook.md`; `/health/` 200.

Pass: every step works as written, with no undocumented workaround.

Owner sign-off:

## 6. Acceptance re-run, corrected ledgers — NOT-MET

Falsifiable: acceptance, provider-replay, refund, ownership and restore
exercises pass at this commit; ledgers point at real replacement tests.

Evidence: concurrency/parity/ledger artifacts #127, invariants #89, provider
replay pins (`backend/orders/tests_webhooks.py` `test_replayed_event_id_has_no_second_effect`),
restore drill above; CI `backend-tests` + `secret-scan` green at `3fc5ed0`.
`scripts/pg_baseline.json` certifies no failing id (2026-12-26). Block:
`backend/docs/test-gaps.md` floor is a 2026-10-23 measurement — no both-engine acceptance run artifact at `3fc5ed0` exists in-tree.

Owner sign-off:

Verify: `python scripts/changelog_figures.py floor --task <id>` on both
engines at the candidate commit, `python scripts/pg_gate.py`, `python scripts/doc_claims.py --base origin/feat/add-frontend`.
