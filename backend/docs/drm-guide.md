# DRM / licensing guide

Scope: the entitlement, licensing, metering and telemetry line ("DRM") and the
commerce core it sits beside. This is a design and review guide for agents and
staff, not a licence: terms live in `LICENSE`, the plain-language summary in
`LICENSING.md`, and the token/telemetry formats in `contracts/README.md` (on the
DRM branches).

Reading order: `CONTRIBUTING.md` (setup, tests, PR flow), `backend/docs/conventions.md`
(code rules), then this file.

Describes the restacked line as of 2026-12-17: s1 `a6b992fe` plus s2a `4d92873e`
(#335), s2b `a39d6840` (#336), s2cd `3fb70e63` (#337), s3 `14c025de` (#338); #332
is the WIP pointer. Re-read the code at the head you are working on; line numbers
and helpers move between restacks.

## Intent

The DRM line exists to:

- tell the owner (and whoever operates the store) when a deployment is outside
  the commercial terms - missing/expired token, monthly volume beyond the
  free tier, more installations than the licence allows;
- make the record defensible: a signed token verified locally, stored live
  rates, a signed air-gap snapshot, an outbox with a durable audit trail;
- degrade convenience features only, and only after a grace period.

Entitlement is **advisory**. It is a commercial reminder and a UX gate for
convenience surfaces - it is never an authorization source and never a
correctness gate for the business.

## Non-goals - what must NEVER be added

These are owner rulings, not preferences. A PR that adds any of them is wrong
even if the tests pass:

1. **Licence checks in money paths.** Checkout, cart, pricing, payment intent,
   webhooks, refunds, returns, order state transitions, inventory commit and
   held-capture refund must never import or consult the entitlement engine.
2. **`is_staff` fallbacks.** Authorization goes through capabilities in
   `common.permissions`, never a staff flag fallback.
3. **Hardcoded currency rates.** Rates come from `CurrencyRate` rows written by
   the refresh command; no rate table in code, config or tests used as a
   production default.
4. **Blocking banners.** The admin banner is informational, non-blocking and
   session-dismissible.
5. **RBAC gating.** Staff management, roles, permissions, login, sessions and
   MFA are never entitlement-gated. `0x04` has no consumer.
6. **Entitlement as authorization.** No `if entitlement: allow` on a security
   boundary; the capability check is the authorization.
7. **Silent downgrades on configuration errors.** A missing token, bad
   signature, missing rate or unreadable database is a warning, not a lock.
8. **Per-jurisdiction cap tables or token-format forks.** One limit set, one
   token shape, versioned contracts.

## Policy register (dated, attributable)

Owner rulings for #332 and the #335-#338 stack, restated here on 2026-12-17
from the owner brief. Any change to them needs a new dated owner decision in
the PR, not a code comment.

- Entitlement is advisory, never an authorization source.
- Fail **open** for licence/config errors; fail closed only for detected wiring
  removal, and even then only convenience bits clear.
- The free tier never expires. Counting is local; one currency-independent
  limit set, with live stored rates used only to establish equivalence (FX never
  creates a second limit). No hardcoded rates.
- Grace before degradation: 30-day renewal notice, 30-day expiry grace,
  14-day breach grace (free over-limit and seat overage).
- Checkout, refunds, returns, order state, inventory and RBAC are never in the
  blast radius.
- RBAC is excluded/ungated; a narrow lock on **new staff enrollment** is
  allowed. Admin banner is non-blocking. Monitoring/dev warnings are the
  fail-open channel.
- Yearly licences now; multi-tier later through distinct keys. 30-day renewal
  notice + 30-day expiry grace. Clock rollback never extends `exp` or grace.
- Phone-home is optional: telemetry to a configured HTTPS collector (a
  Cloudflare Worker + D1 receiver is one owner-approved option) and an air-gap
  signed snapshot when there is no network.

## Architecture map (restacked branches)

| Module (path on the DRM branches) | Responsibility |
|---|---|
| `backend/ops/entitlement` | The engine: token parse/verify, deployment identity, feature mask, metering, grace, seat notice, telemetry payload/outbox, wiring integrity, compliance snapshot. |
| `backend/ops/currency` | Rate reading and conversion: `rate_to_inr`, `minor_to_inr_minor`, freshness/clock-skew checks. One stored quote per currency. |
| `backend/ops/management/commands/refresh_currency_rates` | Rate refresh: HTTPS-only source, whole payload validated before any write, atomic write, no partial refresh. |
| `backend/ops/models` | `DeploymentIdentity` (salt, snapshot keypair, clock watermark, breach first-seen, telemetry cadence/period, integrity flag), `TelemetryOutbox` (payload, period, generation, status, attempts, lease), `CurrencyRate`, `SeatOverageNotice`, `NodeHeartbeat`. |
| `backend/ops/tasks` | Celery tasks: telemetry beat, node heartbeat sweep (calls `prune_stale_heartbeats`). |
| `backend/ops/views` | Dashboard with bounded sales window, compliance snapshot route. |
| `backend/ops/admin` | Site Settings; signed snapshot download entry point on the singleton change form. |
| `backend/config/settings` | Licence/key/endpoint/seat-key settings, beat schedule, cadence constants. |
| `backend/config/admin` | MFA admin site; non-blocking entitlement banner in `each_context`. |
| `backend/config/celery` | Beat schedule installation (`CELERY_BEAT_EXTRA_SCHEDULE`). |
| `backend/common/admin` | Central entitlement guard for admin actions, one-item throttle, confirmation interstitial, eligibility hooks, exemption list. |
| `backend/common/roles` | `CAPABILITY_FEATURE_BITS` (empty) - the explicit statement that no capability maps to a degradable bit. |
| `backend/common/permissions` | Capability checks and role assignment (`user_may_assign_role`); no entitlement input. |
| `backend/accounts/admin` | Staff/customer admin, role widget, narrow new-enrollment guard. |
| `backend/orders/admin`, `backend/products/admin` | Money/RBAC exemptions and eligibility filters for bulk actions (refund decisions exempt; eligibility filtered before the throttle). |
| `backend/ops/migrations/0004..0008` | Identity/clock/breach, currency rate, telemetry outbox, enqueued period, outbox generation. |
| `contracts/README.md` (DRM branches) | Token, limits, mask, precedence, grace timelines, error taxonomy, seat notice, telemetry beat. |

The core it must not touch: `backend/orders` checkout/payment/webhook/refund
modules, `backend/products` inventory writers, `backend/accounts` auth/RBAC.
The import-graph ratchet in `backend/tests/test_import_graph.py` is the proof
of no new edge; money-path tests are the behavioural proof.

## Mask, status and error model

Feature bits (`ops.entitlement`):

| Bit | Name | Consumer |
|---|---|---|
| `0x01` | core | Commerce plus all RBAC. Never cleared. |
| `0x02` | exports | CSV exports, cohorts, explicit date ranges over 7 days. |
| `0x04` | staff management (reserved) | None. RBAC is never gated. |
| `0x08` | bulk | Bulk admin mutations beyond one item. |
| `0x10` | reserved | None. |

Compliant mask is `0x1F`; after the applicable grace only convenience bits
clear, giving `0x05` (core + reserved `0x04`). Subtractive only: a bit can
clear, never appear. Status precedence: `EXPIRED > BREACH_SEAT_CAP >
BREACH_FREE_CAP > COMPLIANT`. Error classes: missing/invalid token, config,
integrity, expired, clock skew, over-limit free, over-seat commercial,
compliant.

Fail-open matrix (what a future agent must preserve):

| Condition | Result |
|---|---|
| Missing/malformed/badly-signed token | Free licence, no exception. |
| Missing or stale currency rate | Config warning; last-known-good mask; never a zero meter or breach. |
| Telemetry network failure / air-gap | Silent retry through the outbox. |
| Unreadable DB during a guard | Fail open with a debug log. |
| Detected wiring removal (AST guard, missing task/route/key/beat entry) | Integrity error: convenience bits clear (`0x05`); `0x04` and money stay. |

Integrity detection is the only fail-closed path, and its blast radius is the
convenience mask. It is implemented in `assert_wiring_integrity` with AST
consumer guards over `orders/admin.py`, `products/admin.py`, `accounts/admin.py`,
`common/admin.py`, `ops/views.py`, `ops/services.py` (all six exist on main) plus
key/endpoint/task/service/schedule checks.

## Metering, money and currency

- Monthly GMV is metered in paise (INR minor units) from paid orders in the
  revenue statuses, net of processed refunds (clamped at zero). The order count
  uses completed orders only - terminal fulfilled or delivered, counted once -
  and a fully refunded order stops counting. `max_order_gmv` is carried in the
  token and is informational only; it never clamps metered GMV.
- `max_monthly_orders` counts those completed orders in the same window.
- The store's order currency need not match the licence currency; conversion
  uses the stored `CurrencyRate` for the order's currency (ISO 4217 exponent
  aware) and the same live rate converts the cap for equivalence. One limit,
  never two.
- A rate is usable only inside its freshness window and not beyond the
  future-skew allowance; `rate_timestamp_problem` is shared by the reader and
  the refresh command so they cannot disagree.
- The refresh command streams a bounded body, validates the whole batch
  (scheme, base, timestamps, storage bounds) before the first write, and writes
  atomically. A failed refresh leaves the previous rates untouched.
- Do not "fix" a missing rate by assuming `1`, `0`, or a hardcoded peg. A
  missing rate is a configuration warning.

## Grace, clock and expiry

- Renewal notice: 30 days before `exp`. Renewal grace: 30 days after `exp`,
  then convenience bits clear. Breach grace: 14 days from the durable first
  sighting per reason (`DeploymentIdentity.breach_first_seen`), for free
  over-limit and seat overage. The free tier itself never expires.
- Grace windows are selected by status; a breach grace never extends the paid
  mask past the expiry grace.
- Clock: `_effective_now` is `max(system now, persisted watermark)` and the
  watermark only advances, so a rollback cannot extend `exp` or a grace window.
  A rollback beyond tolerance warns (banner + log) but never hard-locks.
- The seat/deployment cap counts only in production: staging/dev/test never
  count (the GMV/order meter itself is local and runs everywhere). Seats are
  distinct active human staff PKs; deployments are installations with
  continuity (pods, workers, restarts count once). A signed seat notice must
  match the licence and be fresh before it can add a breach.

## Telemetry and phone-home

- Optional by design: the default endpoint is a reserved `.invalid` host, so an
  unconfigured deployment is silent rather than phoning a real host. A remote
  collector must be HTTPS; loopback HTTP is allowed for development.
- Payload: zero PII, monthly aggregates and KPI context. Contract version
  `telemetry-v1`; changing the shape is a contract change with a version bump.
- Outbox: one row per deployment+period (replaced on re-enqueue), leased with a
  conditional update, generation-guarded acknowledgements, bounded retries to
  a dead state. Delivery is at-least-once; the lease claim is what keeps two
  concurrent flushers from posting the same row.
- Air-gap: `cartwright-compliance-snapshot-v1` signed by a deployment-local
  Ed25519 keypair; the private key never leaves the database, the embedded
  public key is self-asserted and never trusted by default.
- A collector acknowledgement may carry a signed seat notice; it is verified
  against the distinct seat key before it can influence a breach.

## Admin surfaces, banner, RBAC and enrollment

- Every changelist action goes through `RoleAwareModelAdmin._entitlement_guard`:
  exports need `0x02` (else 402); other bulk actions throttle to one item when
  `0x08` is clear. Exemptions are declared per action and are reserved for
  money/RBAC writers (refund decisions, compliance snapshot). Eligibility
  filters run **before** the throttle and drive both preview and execution.
- The confirmation interstitial shares the throttle selection, so it can only
  promise what execution will attempt.
- The banner is informational, session-dismissible and never blocks; config
  and integrity get distinct wording.
- RBAC: `CAPABILITY_FEATURE_BITS` is empty; `user_may_assign_role` takes no
  entitlement input; no `is_staff` fallback. The only licence guard is
  `new_staff_enrollment_allowed` on creating a new staff account - existing
  staff keep every operation in every licence state.

## Extending safely

Before any extension, re-read the fail-open matrix and the non-goals.

**New feature bit**
1. Pick a free bit (above `0x10`), add the `FEATURE_*` constant and a
   `resolve_feature_bit` name.
2. Add it to `CONVENIENCE_FEATURES` only if it may clear after grace. A bit that
   guards RBAC or money does not exist - stop.
3. Wire the consumer through the central admin guard or an explicit
   capability; never a direct entitlement import in a money module.
4. Tests: mask matrix (compliant, breach-in-grace, breach past grace, expired
   past grace, integrity, config), RBAC invariance, money-path invariance,
   `0x04` never cleared. Update this guide and the mask docs.

**New tier key**
1. Generate a distinct Ed25519 keypair per tier; publish the public key via
   `LICENSE_PUBLIC_KEYS` (kid -> entry). Never reuse a key across tiers and never
   commit a private key.
2. The `kid` is tier-bound: a token signed for one tier must not open another.
3. Multi-tier ships later through distinct keys; do not fork the token shape.
4. Tests: rotation (old+new kid), unknown kid falls back to free, tier with null
   caps never breaches caps/seats.

**New metric**
1. Add it to the metered window and to `_meter_problems` with an explicit
   breach reason and status precedence, or keep it informational and say so.
2. No PII, no per-customer data; if it enters telemetry, it is a contract change
   (version bump in `contracts/`).
3. Missing inputs are a config warning, never zero. Reuse the same rate and
   clock sources.
4. Tests: threshold boundary, refund/netting, missing input, grace first-seen.

**New jurisdiction / currency**
1. Add the currency to the rate source and check that its ISO 4217 code is
   listed in `CURRENCY_EXPONENTS` (`common.money.currency_exponent`): an
   unlisted code silently gets the two-decimal default, so a zero- or
   three-decimal currency must be added explicitly. Only a no-minor-unit code
   returns `None`, and the conversion raises for that.
2. Do not add a per-jurisdiction cap table or rate constant. One limit set.
3. Tests: zero-, two- and three-decimal currencies against the same cap; stale
   and future quotes; no hardcoded rate.

**New admin action or surface**
1. Use the central guard; declare a capability.
2. Declare an exemption only for a money/RBAC writer, with a comment naming the
   ruling.
3. Declare an eligibility filter if the action can skip rows, before the
   throttle.
4. Tests: throttled and unthrottled, mixed selection with an ineligible row
   first, confirmation preview equals execution, degraded mask.

## Legal writing rules

Owner priority: the written record must stay defensible. Every PR body, review
reply, code comment and doc line can end up in a dispute, an audit or a
customer conversation. Write so that nothing is easy to strip and nothing
blames someone else.

Rules:

1. **No overclaiming.** Never "guaranteed", "enforced", "secure",
   "tamper-proof", "cannot be bypassed", "impossible". State what the code does
   and where its limit is.
2. **Never restate licence terms** outside `LICENSE` or the signed contract.
   Point to them; do not paraphrase prices, caps or permissions in code or docs.
3. **Mark counsel-pending items provisional**, with a date and an owner. Never
   present draft legal wording as final.
4. **Keep decisions dated and attributable**: date, person/role, PR or issue.
   "Owner ruling, 2026-12-16, #332" survives a restack; "we decided" does not.
5. **No promises or legal hedges in comments.** No "TODO: remove after launch",
   no "temporary until legal signs off" without an owner and a date.
6. **No phrasing that implies entitlement authorizes access.** The capability
   check is the authorization; the licence is advisory.
7. **Describe fail-open as a decision**, not an accident or a bug to be "fixed"
   later.
8. **Never blame a person or another PR** in a reply. State the fact, the
   evidence and the fix.

Examples:

| Bad | Good |
|---|---|
| "The licence is enforced on every money path." | "The licence gate is advisory and never runs on checkout, payment, refund or RBAC paths (owner ruling, YYYY-MM-DD, #332)." |
| "Entitlement authorizes exports." | "With the exports bit clear, the admin export action answers 402; the capability check remains the authorization." |
| "This is secure and cannot be bypassed." | "The token signature is verified locally; an invalid token falls back to the free tier by design (fail open)." |
| "Free tier includes N orders per month." | "Free-tier limits live in the licence contract; see `LICENSE` and `LICENSING.md`." |
| "TODO: remove this legal hedge after launch." | "Provisional wording, counsel pending; the owner and date are recorded in the PR. Do not publish before sign-off." |
| "Grace is guaranteed for 30 days." | "Renewal grace runs 30 days after `exp`; after that only convenience bits clear (`ops.entitlement` constants and tests)." |
| "Staff management is locked by the licence." | "RBAC is never licence-gated; only new staff enrollment has a narrow guard." |
| "Devin was wrong again." | "Checked at head `14c025de`: the guard now filters eligibility before the throttle, so the finding is addressed; evidence: the mixed-selection test." |

## Pre-flight checklist (before touching DRM)

- [ ] Classify the surface: money path, RBAC, convenience admin, telemetry,
      metering, identity/keys. If it is a money path, stop and reconsider.
- [ ] Confirm no new import edge from a money/RBAC module to `ops.entitlement`
      (the import-graph ratchet must stay at its pinned count).
- [ ] Decide the failure direction: licence/config error -> fail open with a
      warning; wiring removal -> integrity, convenience bits only.
- [ ] Check mask impact: which bit, what clears after grace, is `0x04` or a
      money path touched? It must not be.
- [ ] Check the DB work: one cached context per request, no lock in a money
      writer, no network call in a request path.
- [ ] Check rates: stored live quote, explicit ISO exponent, no hardcoded rate,
      missing rate is a warning.
- [ ] Check the clock: use `_effective_now`, never `timezone.now` directly for
      expiry/grace.
- [ ] If the token, limits, mask or telemetry shape changed: update
      `contracts/` and version it.
- [ ] If migrations changed: `python manage.py makemigrations --check --dry-run`.
- [ ] Run `python manage.py check` and the entitlement/admin/money-path suites
      on PostgreSQL, plus `ops.tests_entitlement`.
- [ ] Write the PR body, replies and comments with the legal rules above; date
      and attribute every decision.
- [ ] Update this guide and add a `backend/docs/changes.md` row.

## Appendix: Devin review catalog at the restacked heads

Collected from the review threads on #332 and #335-#338. 39 distinct findings:
17 on #332, 2 on #335, 4 on #336, 7 on #337, 9 on #338. Checked against the code
at `14c025de` (s3 head, which contains the whole stack): 31 are addressed at
that head, 8 still hold. Replies in the threads lag the code; the evidence below
is the code, not the reply.

Still open at `14c025de`:

| PR | Where | Claim | Evidence at head |
|---|---|---|---|
| #335 | `ops.entitlement` key map / `config/settings.py` | `LICENSE_PUBLIC_KEYS` from the environment is never loaded, so a rotated kid token falls back to free. | `settings.py` defines only `LICENSE_PUBLIC_KEY`; `_license_public_keys` reads a setting nothing sets outside tests. |
| #336 | `ops.entitlement` `_seat_over` | A verified signed notice with an installation overage is ignored when local staff count is within the allowance. | `_seat_over` returns `human_seat_count() > allowed`; the notice's `active`/`over_cap` installation count is not used. Policy says seats are humans - resolve the contract wording with the owner. |
| #337 | `ops.entitlement` `build_monthly_kpi_context_safe` | After an integrity failure, a metering-rate failure on the retry returns a full mask and clears the integrity flag. | The second attempt's exception falls to the fallback `EntitlementContext` with `FEATURE_ALL` and `integrity_failed=False`. |
| #337 | `ops.entitlement` `_endpoint_insecure` | A malformed collector URL (unbalanced IPv6 bracket) raises `ValueError` before the outbox can record an error. | `urlparse` raises and neither `_wiring_endpoint_problems` nor `_post_telemetry` catches it. |
| #338 | `ops.entitlement` `_breach_grace` call site | A recurring breach reuses the old first-seen timestamp after a compliant period, so grace ends early. | `_breach_grace` is only called when `breaches` is non-empty; compliant evaluations never clear the stored map. |
| #338 | `backend/accounts/admin.py` | The new-enrollment pause covers the add form but not promoting a customer to staff on the change form. | `has_add_permission` checks `_new_enrollment_blocked`; `save_model` checks only `_staff_management_locked`, which is always False. |
| #338 | `backend/accounts/admin.py` | Bulk staff deletion is still throttled to one row under a degraded licence. | `StoreUserAdmin` declares no `entitlement_exempt_actions`; `delete_selected` goes through the central guard. |
| #338 | `backend/config/admin.py` | A cross-site GET with `dismiss_entitlement_banner` dismisses the banner (and later integrity alerts) for the session. | `each_context` sets the session flag from the query parameter with no method/origin check. |

Addressed at `14c025de` (spot-checked in code): month-end finalisation and
historical-period licence terms; generation-guarded outbox acknowledgements;
ISO-exponent currency conversion and atomic rate refresh; dashboard window
bounds and explicit historical ranges; bulk eligibility before the throttle
(orders, products, refund queue); confirmation preview equals execution;
refund-decision exemption; HTTPS-only remote telemetry and rate sources;
grace selected by status; snapshot consumer-guard sentinels; heartbeat sweep
task registered; staff-management lock removed from RBAC (both #338 lock
findings are moot under the never-gate-RBAC ruling).

## Appendix: provisional / owner questions

- The metering path converts order GMV and the cap with stored live rates; one
  policy line says live rates are for display only. The code's reading is
  "equivalence, never a second limit" (`_meter_problems`). Confirm wording with
  the owner before changing behaviour.
- The free monthly order figure in `FREE_LIMITS` and the figure on
  `LICENSING.md` differ. Do not change either unilaterally; owner decision
  pending.
- Seat overage: contract text counts installations, the engine counts humans.
  Owner ruling needed (see the catalog row above).
