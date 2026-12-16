# Telemetry and license verification

This page is the product-documentation content for `/docs/telemetry`. It
describes the Cartwright telemetry contract v1 on this feature branch. The
machine-readable source of truth is
[`contracts/telemetry-v1.json`](../contracts/telemetry-v1.json), with an
example instance in
[`contracts/telemetry-v1.example.json`](../contracts/telemetry-v1.example.json).
Token, feature-mask, status, grace, and seat-overage rules are documented in
[`contracts/README.md`](../contracts/README.md). License terms are in
[`LICENSE`](../LICENSE) and the plain-language summary in
[`LICENSING.md`](../LICENSING.md).

> **Deployment status — not live yet.** This page documents the v1 contract
> on a feature branch. The client-side beat is implemented on that branch;
> the **receiving Worker is a separate repo/service, also on a feature
> branch, and is not live until it is deployed and configured**. The
> client's default endpoint (`https://telemetry.cartwright.invalid/v1/beats`)
> is a `.invalid` placeholder — beats to it go nowhere until a real
> endpoint is configured. Statements below about what the receiver stores,
> reads, or retains describe the **specified design once deployed**, not
> current production processing. The 24-month retention figure is a
> product target pending counsel confirmation (see "Retention").

## What telemetry is for

The telemetry beat is a license-verification and entitlement-metering
report. For the free BSL tier it reports whether the store is within the
free limits. For paid tiers it reports the usage recorded against the
signed license token. For studio licenses it also provides deployment and
usage logging used for billing insight.

It is **not** advertising analytics, marketing tracking, session replay, or
error tracking. Error tracking (Sentry) is a separate, operator opt-in
system; see "Telemetry is not Sentry" below.

## Exactly what is sent: 12 leaf fields

Every beat is one JSON object with **exactly 12 leaf fields** — no more, no
fewer. The schema forbids additional properties at every level
(`additionalProperties: false`).

| # | Field | Meaning | Format / constraint |
|---|---|---|---|
| 1 | `schema_v` | Telemetry contract version | Always the integer `1` |
| 2 | `lic_id` | License identifier from the signed license token (or the free community license id) | String, 1–128 characters |
| 3 | `deployment_id` | Pseudonymous deployment identifier for this installation | String matching `^[0-9a-f]{64}$` (64 lowercase hex characters, e.g. a SHA-256-shaped id) |
| 4 | `period` | Calendar month the metrics describe | String `YYYY-MM` |
| 5 | `currency` | Currency the GMV integer is denominated in | String matching `^[A-Z]{3}$` (e.g. `INR`) |
| 6 | `metrics.gmv_exact_reported` | Gross merchandise volume for the period | **Integer minor units (paise for INR)**, `minimum: 0` — see below |
| 7 | `metrics.orders_exact_reported` | Completed orders for the period | Integer `>= 0` |
| 8 | `metrics.active_nodes` | Live deployments of this installation (HPA/workers/rolling collapse to one; non-production never counts) | Integer `>= 1` |
| 9 | `state.status` | Primary compliance status | One of `COMPLIANT`, `BREACH_FREE_CAP`, `BREACH_SEAT_CAP`, `EXPIRED` |
| 10 | `state.breaches` | Every breach condition currently detected (can be empty) | Array of unique items, each one of `GMV_EXCEEDED`, `ORDERS_EXCEEDED`, `MULTI_DEPLOYMENT` |
| 11 | `state.app_version` | Running application version | String, 1–32 characters |
| 12 | `state.uptime_hours` | Hours the application process has been up | Integer `>= 0` |

Example instance (from `contracts/telemetry-v1.example.json`):

```json
{
  "schema_v": 1,
  "lic_id": "bsl-community-tier",
  "deployment_id": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
  "period": "2026-12",
  "currency": "INR",
  "metrics": {
    "gmv_exact_reported": 24500000,
    "orders_exact_reported": 142,
    "active_nodes": 1
  },
  "state": {
    "status": "COMPLIANT",
    "breaches": [],
    "app_version": "0.1.0",
    "uptime_hours": 412
  }
}
```

### Money is integer minor units (paise)

`metrics.gmv_exact_reported` is an integer count of minor currency units,
never a float and never a decimal string. For INR that unit is the paise:
INR 1.00 = 100. In the example, `24500000` paise = INR 2,45,000.00. The
free-tier GMV limit of INR 2,00,000 is therefore `20000000` paise. License
token limits use the same integer-minor-unit convention; see
[`contracts/README.md`](../contracts/README.md).

## Zero customer PII — explicitly

The beat contains **zero customer personal data**. It never sends:

- customer (or staff) names, usernames, email addresses, or phone numbers;
- delivery/billing addresses, or any part of an order or payment record;
- order numbers or payment-gateway identifiers;
- the store's URL, hostname, store name, or any free-text field;
- IP addresses, `User-Agent` strings, referrers, cookies, or any other
  request headers;
- passwords, tokens, license-token signatures, exact credentials, or any
  secret.

Two identifiers are sent, and they should be described honestly:
`lic_id` and `deployment_id` are stable **pseudonymous** deployment/license
identifiers. They link the monthly aggregates of one deployment together
(that linkage is how license verification and seat counting work). They
are not customer data and do not by themselves identify any individual
customer or staff user — but like any pseudonymous identifier they may be
capable of identifying a sole-trader/single-brand operator when combined
with licence/account records, and must be handled accordingly.

### Cloudflare Worker edge caveat

Once deployed, beats are to be received by a Cloudflare Worker (separate
repo, feature branch — **not live until deployed/configured**; see status
note at the top). As with any HTTPS service behind Cloudflare, the
Cloudflare network itself may transiently process the connection at the
edge (including the source IP needed to route the TLS connection) — that
transient network processing is outside the application's control and is
governed by Cloudflare's own processing.

Within the application boundary, the specified Worker design is that it
does **not** read, log, or store IP addresses or IP headers (it does not
read `CF-Connecting-IP`, `X-Forwarded-For`, or equivalent headers for the
beat), and no IP header is read or stored at the Worker for telemetry. If
that application-level rule ever changes, this page and the privacy policy
must change with it — and this must be verified against the deployed
Worker before any of it is described as live behaviour.

## When beats are sent

- **Cadence:** a new beat becomes due **6 hours ± 30 minutes of jitter**
  after the previous scheduling (base setting
  `CELERY_BEAT_TELEMETRY_SECONDS=21600`, jitter ±1800s). The jitter spreads
  load across deployments instead of aligning every install to the same
  minute. A separate check runs on a **≤5-minute tick**
  (`CELERY_BEAT_TELEMETRY_CHECK_SECONDS=300`): each tick flushes due
  outbox rows and enqueues a new beat only once its due time has passed.
  So the *scheduled* cadence is 6h ±30m, but do **not** rely on a hard
  ≤6.5h absolute bound — actual enqueue/send can slip past the due time by
  up to one check tick (plus retry backoff when offline).
- **Timeout:** each beat attempt has a **5-second timeout**.
- **Local outbox:** beats are queued in a deployment-local outbox before
  sending — **one row per deployment/period** (re-enqueueing for the same
  deployment and period updates that row with the freshest payload rather
  than appending). Terminal rows (`sent`/`dead`) are **purged after 30
  days**; see "Retention".
- **Offline-first, silent failure:** a failed, timed-out, or refused beat
  fails silently from the store's point of view — no error page, no blocked
  checkout, no operator alarm raised by the beat itself. The store keeps
  selling offline-first; the next scheduled beat carries the then-current
  monthly aggregates, so a missed beat does not lose the month's totals.

## Clock policy

The client persists a monotonic "last seen" watermark and evaluates licence
state at **effective now** = `max(system now, watermark)`. A system clock
that moves backwards therefore never extends `exp` or a grace window, and a
detected rollback is a `CLOCK_SKEW` warning in the admin banner and Sentry -
never a hard lock, and never a reason to block commerce or staff management.
Small skew is tolerated (300 s default; 60 s for `iat`). Non-monotonic
timestamps in a rate quote are a configuration warning, not a breach.

## Optional phone-home

Verification is offline: the Ed25519 token is checked locally and the network
is never required for entitlement. Where an operator runs the optional
phone-home (the Cloudflare Worker + D1 endpoint in a separate repository) it
is best-effort only: failures are silent, nothing customer-identifying is
sent, and offline operation is unaffected.

## What happens near and at the limits

Enforcement is tiered so a store is warned before it is degraded, and
checkout is never the thing that gets switched off:

- **At or above 90% of a limit — warning only.** When monthly GMV or
  completed orders reach at least 90% of the applicable limit, the operator
  gets a warning in the store admin. Selling and features continue
  unchanged (the computed `featureMask` stays `0x1F`).
- **Above a limit — breach and non-core degradation.** A cap is breached
  only when the measured value **exceeds** the limit (`value > limit`);
  sitting exactly **at** the limit is compliant. On breach, the computed
  `featureMask` drops to `0x01` (core only): non-core licensed features
  (exports/cohorts/date-ranges, bulk mutations) are disabled; staff/RBAC is
  while **core — the live storefront, checkout, and order operations — is
  never disabled. Compliant `featureMask` is `0x1F`; see
  [`contracts/README.md`](../contracts/README.md).
- **Expiry and grace** follow the license token: a validly signed but
  expired token (`exp <= now`) reports `EXPIRED` and its effective limits
  fall back to the free limits immediately (with `strict_privacy` forced
  `false` on that fallback), but for **30 days after `exp`
  the full paid `featureMask` (`0x1F`) is preserved** (a renewal notice is
  due 30 days before `exp`); after grace only convenience bits clear
  (`0x05`), never RBAC or money access. Free-tier over-limit breaches have
  a 14-day grace; the free tier itself never expires. Ordering/precedence
  of the single `state.status` value is in `contracts/README.md`.

In-product warnings and degradation are product mechanics; they do not by
themselves grant or remove legal rights. The legal position for the free
tier is the BSL Additional Use Grant in [`LICENSE`](../LICENSE).

## Free vs paid vs studio behaviour

| Tier | Limit source | Telemetry behaviour |
|---|---|---|
| **Free fallback (BSL)** | Client-side free entitlement when there is no valid paid token: INR 2,00,000 GMV / 500 completed orders per calendar month (whichever is *exceeded* first), at most 1 deployment — mirroring the Additional Use Grant (individual/single-brand own-goods, one live storefront) | Exact beat: the free fallback always reports exact figures (`strict_privacy` is paid-token only and always `false` here). Exceeding a free limit (strictly greater than) triggers the ≥90% warning / breach-degradation path above and a `BREACH_FREE_CAP` status. |
| **Paid `single_brand`** | Signed license token limits — exactly `{currency, max_monthly_gmv, max_monthly_orders, max_deployments, max_order_gmv}`, integer minor units, `null` = unlimited (missing/invalid keys = invalid token → free fallback) | Beat reports usage against the token limits. Exceeding any GMV/order cap also yields `BREACH_FREE_CAP` (the name applies to paid caps too) and drops the mask to `0x01`; the token's deployment-seat cap yields `BREACH_SEAT_CAP` when exceeded. |
| **Studio** | Signed license token minted with all caps `null`; unlimited deployments and no GMV/order cap as a matter of the commercial studio license | Beat is still sent: usage logging for billing insight against the studio terms. While valid, a studio license never breaches caps/seats. (An *expired* studio token falls back to free limits like any paid token.) |
| **Enterprise** | Signed license token limits (any dimension may be `null`) | Beat reports usage against the token; `strict_privacy` (paid-token only) may be enabled by agreement. |

Agency/studio/client deployments are commercial-license only under the BSL
grant — there is no free agency right. Studio unlimited-deployment /
no-cap / billing-insight telemetry is a commercial-license policy, not part
of the free Additional Use Grant.

## `strict_privacy` rounding

`strict_privacy` is a **paid-token-only** setting: it can be `true` only
when a **live** (unexpired) valid paid license token carries it. The free
fallback (missing, malformed, or invalidly signed token) always uses
`strict_privacy: false` and reports exact figures — and so does an
**expired** token's fallback, even though that token was validly signed
when issued. Rounding cannot be asserted without a live paid token.

Where a valid paid deployment's token sets `strict_privacy: true`, it does
not report exact monthly GMV/order figures. Instead, the two reported
integers are rounded before sending:

- GMV: rounded to the nearest **Rs 10,000** (i.e. the nearest 1,000,000
  paise), half-up;
- Orders: rounded to the nearest **100 orders**, half-up.

Example: exact GMV of INR 2,45,000 (`24500000` paise) rounds to INR
2,50,000 (`25000000` paise); exact orders of 142 round to 100. The field
names (`gmv_exact_reported`, `orders_exact_reported`) stay the same — under
`strict_privacy` they carry the rounded values, and the receiving side
treats them as approximate. `active_nodes`, identifiers, period, and state
fields are not rounded: seat/deployment counting and license state stay
exact even under `strict_privacy`.

## Retention

**Product target, pending counsel confirmation — not live behaviour.**
Once the receiving Worker is deployed, it is designed to store beat
**aggregates** (the 12 fields above, keyed by license/deployment and
period) for a **24-month product target** from the end of the period
month, after which the stored aggregates are deleted. The receiver is a
separate repo on a feature branch and is not live until deployed and
configured, so this describes intended retention, not current production
processing. No raw request logs carrying personal data are part of the
specified telemetry store, and customer PII is never stored because it is
never sent. Aggregate telemetry retention is separate from a store's own
order/account retention (see `backend/docs/retention.md` in the
repository).

**Local outbox (client-side, distinct from receiver retention).** Before
sending, beats sit in the deployment's local telemetry outbox: one row
per deployment/period, holding the same 12-field aggregate payload (and
therefore no customer PII). Rows stay pending until sent (or marked dead
after repeated failed attempts); **terminal rows (`sent`/`dead`) are
purged after 30 days**. This 30-day local purge is separate from the
receiver-side 24-month product target above, which begins only once the
receiver is deployed and a beat is actually delivered.

## Air-gapped deployments: signed compliance snapshot

Telemetry must not make an offline store impossible to license or audit. A
deployment with no outbound connectivity (air-gapped) instead produces a
**signed compliance snapshot** in format
**`cartwright-compliance-snapshot-v1`**:

```json
{
  "format": "cartwright-compliance-snapshot-v1",
  "payload": { "...": "the exact telemetry-v1 payload (12 leaf fields)" },
  "signature": "<base64url Ed25519 signature>",
  "public_key": "<PEM SubjectPublicKeyInfo, deployment-local key>"
}
```

Key facts, precisely:

- The snapshot is signed with a **deployment-local Ed25519 key** —
  generated once per deployment; the private key stays on the deployment
  (in its local identity store) and never leaves it. Only the public key
  is exported, embedded in the snapshot as `public_key` above.
- The signature is Ed25519 over the **canonical payload bytes**:
  `json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`
  encoded UTF-8 — i.e. the payload only, not the envelope. With
  `ensure_ascii=False`, non-ASCII characters are emitted as raw UTF-8
  bytes (not `\uXXXX` escapes), matching the implementation exactly;
  verifiers must use the same form or non-ASCII payloads will not verify.
- A verifier checks snapshot integrity with the **supplied/embedded
  deployment public key** — **not** with the license-token public key
  (that key verifies license tokens only; seat notices are verified only
  with the distinct seat key — see the next paragraph — three separate
  key domains). The embedded key proves the snapshot is internally
  consistent and was produced by whoever holds the matching private key.
- **Seat-notice key is distinct — the license key never verifies seat
  notices.** Resolution: an explicit `SEAT_OVERAGE_PUBLIC_KEY` wins, the
  `SEAT_NOTICE_PUBLIC_KEY` alias applies when the primary is unset; only
  when **neither was configured at boot** does the distinct **embedded
  fallback seat public key** apply; a runtime explicit empty value
  resolves to empty (unusable) and is an **integrity failure**, never a
  fall-through to the license key. See `contracts/README.md`
  ("Seat-overage response").
- **Snapshot evidence stays available under breach.** Compliance evidence
  remains available under (cap) breach on **both** the admin route
  (`GET /admin/compliance-snapshot/`, `reports.read`) **and** the admin
  snapshot-download action, even when the feature mask has dropped to
  `0x01` — while analytics/CSV exports remain gated (**402**) under
  breach. (Integrity tamper still fails closed with 402.)
- **Trust requires pre-registration/out-of-band binding.** An embedded key
  alone does not prove *whose* deployment produced the snapshot. The
  deployment public key must be pre-registered with the Licensor (or bound
  to the licence/deployment through an out-of-band channel) before
  snapshots signed by it are trusted; an unregistered key's snapshot is an
  unauthenticated claim pending out-of-band confirmation.

Going offline does not disable metering — it changes the transport, not
the reporting obligation under the license. For the free tier, removing or
circumventing the snapshot mechanism in Production Use has the same
consequence as removing the beat (see `LICENSE`).

## Telemetry is not Sentry

| | License telemetry beat (this page) | Sentry error tracking |
|---|---|---|
| Purpose | License verification, entitlement metering, studio billing insight | Error reporting for operators |
| Payload | Exactly the 12 aggregate fields above, schema-pinned | Exception events/stack context, operator-configured |
| Personal data | Zero customer PII by schema (additional properties are rejected) | Separate scrubbing applies (`send_default_pii` off, `before_send` filtering); governed by the operator's Sentry project configuration |
| Enablement | Built-in for licensed production use (a condition of the free BSL production grant) | Opt-in: only when the operator sets `SENTRY_DSN`; unset = nothing is imported or sent |
| Retention | Beat aggregates: 24-month product target pending counsel, once the receiver is deployed (above) | The operator's Sentry project retention policy |

Do not enable, disable, or reason about one by analogy to the other.

## Changing or disabling telemetry

In Production Use under the free grant, removing, altering, disabling,
blocking, or circumventing the built-in license verification, entitlement
metering, feature gating, telemetry reporting, or compliance snapshot
mechanisms voids the BSL Additional Use Grant immediately and is a breach
of the License for that production use (see `LICENSE`, Additional Use
Grant paragraph (c)). Paid deployments are additionally governed by their
commercial license terms. Paragraph (c) does not restrict non-production
use (local development, testing, security evaluation, proofs of concept),
provided no Production Use is made of a version modified in such use under
the free grant.
