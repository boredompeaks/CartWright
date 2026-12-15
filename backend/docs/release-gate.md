# Release gate — six promotion conditions (#122)

Record of the six minimum conditions in #122 against `origin/feat/add-frontend`
at `3fc5ed0` (post-#200). This file records evidence status only; it does not
change, soften, or close any condition — the owner decides gate criteria.
`MET` means the falsifiable check passes on in-tree evidence at that commit.
`NOT-MET` names the exact missing proof/block. Promotion stays blocked while
any condition is `NOT-MET`. This is distinct from the CI `release gate` job in
`.github/workflows/deploy.yml` (backend-tests + secret-scan on one commit).

| # | Condition (#122 summary) | Status |
|---|---|---|
| 1 | Close catalogue-to-order authority, reservation and compensation gaps | NOT-MET |
| 2 | Prevent admin-to-superuser escalation and encrypt MFA secrets | NOT-MET |
| 3 | Make checkout and payment deterministic | NOT-MET |
| 4 | Operationalise recovery | NOT-MET |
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
default (`PAYMENT_HELD_CAPTURE_AUTO_REFUND`, `backend/config/settings.py:531`,
pinned by `test_flag_default_is_false_and_env_name_is_pinned` in
`backend/orders/tests_held_auto_refund.py`, #193) and `reconcile_payments` is a
read-only detector. With the default flag, a captured-but-refused payment does
not reach `refunded` automatically.

Verify: `python backend/manage.py test tests.test_e2e_concurrency.ReservationRaceTests tests.test_e2e_concurrency.CaptureRaceTests orders.tests_variant_authority orders.tests_held_auto_refund`
(PostgreSQL leg required — the concurrency pins skip without it).
plus, with the flag set on a staging copy, one held capture settling to
`refunded` unattended (#86 acceptance).

## 2. Admin-to-superuser escalation, MFA secrets — NOT-MET

Falsifiable: a staff admin cannot reset or rewrite a superuser account; a
database dump does not divulge TOTP secrets; one TOTP code cannot be consumed
twice concurrently.

Evidence: #133 (`backend/tests/test_superuser_takeover.py`
`test_full_five_step_takeover_chain_is_closed`,
`test_password_change_against_a_superuser_is_refused`), #143
(`backend/accounts/tests_totp_encryption.py`
`test_raw_column_never_holds_plaintext`), atomic watermark #152
(`advance_watermark`, `backend/accounts/models.py:47`), key rotation #197/#176
(`backend/accounts/tests_totp_key_rotation.py`
`test_apply_rotates_old_and_legacy_keeps_new_untouched`), backoff #191.
#61/#62 closed. Block: legacy plaintext is still readable raw —
`backend/accounts/fields.py:34-37` returns it on read and
`test_legacy_plaintext_row_readable_and_verifies`
(`backend/accounts/tests_totp_encryption.py:141`) pins a raw plaintext row
verifying; `test_raw_column_never_holds_plaintext` covers ORM-written rows
only. S1 evidence (#122 C2): `backfill_totp_encryption` is now deploy-wired —
`manage backfill_totp_encryption` in `scripts/release.sh` and
`run_manage backfill_totp_encryption` in `scripts/release-uat.sh`, each
immediately after `migrate` and before `collectstatic`, as a plain call
under `set -euo pipefail` (no swallowing), pinned by
`test_totp_backfill_runs_after_migrate_fail_loud_in_both_release_scripts`
(`backend/tests/test_deployment_contract.py`). Dump-sweep proof:
`test_backfill_sweep_leaves_zero_plaintext_and_is_idempotent`
(`backend/accounts/tests_totp_encryption.py`) seeds a mixed estate (one
already-encrypted row, two legacy plaintext rows written raw), sweeps the
whole raw `secret` column — the bytes a dump carries — and asserts 0
plaintext-shaped rows after the backfill (every row Fernet-shaped and
decrypting to its original secret), with a rerun leaving every raw value
byte-identical. Still NOT-MET: the tolerant legacy read stays by design
(strictening the field is out of scope) and the documented rotation itself
decrypts to plaintext (`migrate accounts 0003`), so migrate alone can still
divulge TOTP secrets outside this release path; the owner owns any MET
call on staging/production-shaped evidence.

Verify: `python backend/manage.py test tests.test_superuser_takeover.SuperuserTakeoverChainTests tests.test_deployment_contract.ReleaseScriptTests accounts.tests_totp_encryption accounts.tests_totp_key_rotation`

## 3. Checkout/payment determinism — NOT-MET

Falsifiable: an idempotent concurrent loser replay/conflicts, never returns
500; provider amount, currency and status are confirmed before a sale commits
(never signature alone).

Evidence: provider confirm #159/#169 (`backend/orders/tests_provider_verify.py`
`test_mismatch_matrix_refuses_without_writes`,
`test_captured_success_commits_once_and_binds_payment_id`;
`backend/orders/provider.py` `fetch_payment_record`), webhook amount/currency
gate #179, deadlock retry #181, guest concurrent same-key checkout commits one
order (`backend/orders/tests_guest_claim.py`
`test_concurrent_same_key_guest_checkouts_commit_exactly_one_order`, #161;
storefront mints one key per attempt, `newAttemptKey` in
`frontend/src/components/checkout/CheckoutView.tsx`). Block: the backend
idempotency key is still optional (`backend/orders/views/checkout.py:929`
`if idempotency_key is None`) — a keyless API checkout can mint a second
payable order; no in-tree proof rejects keyless checkout.

Verify: `python backend/manage.py test orders.tests_provider_verify orders.tests_guest_claim`
(PostgreSQL leg required — the concurrency pins skip without it).

## 4. Recovery operations — NOT-MET

Falsifiable: reconciliation and refund sweeping are scheduled; health degrades
when the async pipeline is dead; a backup restore is rehearsed.

Evidence: beat scheduling #163 (`backend/tests/test_scheduled_money_sweeps.py`,
`reconcile_payments` hourly + `sweep_refund_reservations` daily in
`CELERY_BEAT_EXTRA_SCHEDULE`), held-reconcile heal tick #193, notification
health #156/#194 (`backend/ops/tests.py` `test_health_degraded_when_outbox_row_stale`),
real backup artifact #128 (`scripts/backup.sh`), restore drill
(`backend/tests/test_restore_drill.py`
`test_drill_round_trips_the_test_database_and_cleans_up`).
Code (S4, #122 Option A heartbeat liveness): each completed drain pass stamps
`NotificationDrainHeartbeat` (`backend/common/models.py`,
`backend/common/notifications.py` `drain_notifications`), and
`_notification_pipeline_healthy` (`backend/ops/services.py`) degrades on a
stamp older than five beat ticks even with an empty outbox, with a
fresh-deploy grace (`NOTIFICATION_DRAIN_HEARTBEAT_GRACE_SECONDS`) before the
first stamp; pins in `backend/ops/tests.py` (`HealthEndpointTests` heartbeat
cases). `reconcile_payments` writes nothing (read-only detector).
Block: still NOT-MET — the staging proof below is evidence-needed and not yet
recorded; in-tree pins are not a substitute for it. Gate wording unchanged
(owner-owned).

Verify: `python backend/manage.py test tests.test_scheduled_money_sweeps.ExtraScheduleShapeTests tests.test_celery_scheduling.BeatScheduleShapeTests ops.tests tests.test_restore_drill.RestoreDrillSafetyTests`
plus, on staging: kill worker+beat with an empty outbox and record that
`/health/` degrades (503, `notification_outbox_healthy` false on the staff
endpoint) once the stamp ages past five beat ticks, then recovers within one
drain interval after worker+beat restart.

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

## 6. Acceptance re-run, corrected ledgers — NOT-MET

Falsifiable: acceptance, provider-replay, refund, ownership and restore
exercises pass at this commit; ledgers point at real replacement tests.

Evidence: concurrency/parity/ledger artifacts #127, invariants #89, provider
replay pins (`backend/orders/tests_webhooks.py` `test_replayed_event_id_has_no_second_effect`),
restore drill above; CI `backend-tests` + `secret-scan` green at `3fc5ed0`.
Block: `scripts/pg_baseline.json` still certifies 6 failing ids (2026-10-04,
#77 OPEN) and `backend/docs/test-gaps.md` floor is a 2026-10-23 measurement —
no both-engine acceptance run artifact at `3fc5ed0` exists in-tree.

Verify: `python scripts/changelog_figures.py floor --task <id>` on both
engines at the candidate commit, `python scripts/pg_gate.py` with an empty
baseline, `python scripts/doc_claims.py --base origin/feat/add-frontend`.
