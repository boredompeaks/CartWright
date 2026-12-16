# Contracts

Machine-readable contracts for Cartwright license verification and
telemetry. These files are the v1 contract surface shared by the
application, the license-signing side, and — once deployed — the receiving
Worker.

> **Deployment status (read first).** The receiving Worker is a separate
> repo/service on its own feature branch and is **not live until it is
> deployed and configured**. Nothing in these contracts describes current
> production processing. The client's default telemetry endpoint
> (`https://telemetry.cartwright.invalid/v1/beats`) is a `.invalid`
> placeholder: beats sent to it go nowhere (and fail silently) until a real
> endpoint is configured. Retention and Worker behaviour below are the
> *specified design once deployed*, not live-system claims.

| File | What it is |
|---|---|
| [`telemetry-v1.json`](telemetry-v1.json) | JSON Schema (draft 2020-12) for the telemetry beat. **Frozen for v1** — do not edit in place; a change is a v2 schema. |
| [`telemetry-v1.example.json`](telemetry-v1.example.json) | One valid example beat instance (12 leaf fields). **Frozen for v1** alongside the schema. |
| [`SHA256SUMS`](SHA256SUMS) | Baseline SHA-256 hashes of the two frozen telemetry files above (verify with `sha256sum -c SHA256SUMS` from this directory). |
| [`license-token-v1.example.json`](license-token-v1.example.json) | Example *decoded* paid license token (header, payload claims, placeholder signature). Example only — no private/signing key or usable example token; the embedded license public key shipped in the client is public. |
| [`README.md`](README.md) | This document: token schema, computed feature mask, status precedence, grace, and the seat-overage response. |

Telemetry payload semantics (the 12 leaf fields, paise, zero-PII rules,
cadence, retention target, air-gapped snapshot, Cloudflare edge caveat) are
documented in [`docs/telemetry.md`](../docs/telemetry.md). License terms
are in [`../LICENSE`](../LICENSE) and [`../LICENSING.md`](../LICENSING.md).

## Telemetry beat (summary)

Exact payloads must validate against `telemetry-v1.json`:
`schema_v`, `lic_id`, `deployment_id`, `period`, `currency`,
`metrics.{gmv_exact_reported, orders_exact_reported, active_nodes}`,
`state.{status, breaches, app_version, uptime_hours}` — 12 leaf fields,
`additionalProperties: false` at every level. Money is integer minor units
(paise for INR); `metrics.gmv_exact_reported` has `minimum: 0`.
Status/breach values and their precedence are defined under "Status
precedence" below.

## License token v1

### Form

A paid license token is a **compact JWT signed with Ed25519** (JWS `alg` =
`EdDSA`), verified locally by the client against the configured/embedded
license public key — no network call:

```
base64url(header) "." base64url(payload) "." base64url(signature)
```

- Header: exactly `{"alg":"EdDSA","typ":"JWT"}`. The parser pins the
  header — `alg` must be `EdDSA` and `typ` must be `JWT` — regardless of
  decoder defaults; any other header invalidates the token.
- Signature: Ed25519 over the ASCII bytes of
  `base64url(header) "." base64url(payload)`, encoded base64url without
  padding (64-byte signature → 86 characters).
- The signing private key never leaves the Licensor's signing side. The
  application ships only the (public) license public key and verifies; it
  never signs license tokens. There is no private/signing key or usable
  example token in this repo — see the example file; the embedded public
  key is public.

### Payload claims (actual client schema)

A valid paid token payload carries **exactly these claims** — the parser
enforces the exact claim set (required claims present, no unknown claims;
there is deliberately no `v` claim, no token-bound `deployment_id`, and
no `features`/`featureMask` claim; the feature mask is computed
client-side, see below):

| Claim | Type | Meaning |
|---|---|---|
| `lic_id` | string (1–128 chars) | License identifier. Also sent as `lic_id` in telemetry beats. |
| `tier` | string | Paid tier: one of `single_brand`, `studio`, `enterprise`. (`free` is **not** a paid-token claim value: it is the synthesized tier of the client-side free fallback.) |
| `limits` | object | Entitlement caps — exactly the five keys below. |
| `strict_privacy` (optional) | boolean | Paid-token only, and only ever `true` for a **live** (unexpired) paid token. If `true`, telemetry reports GMV rounded to the nearest Rs 10,000 and orders to the nearest 100 (see `docs/telemetry.md`). Absent means `false`. The free fallback — and an expired token's fallback — always use `false`. |
| `iat` | integer (**required**) | Issued-at, UNIX seconds. Must be an exact int, `exp > iat`, and not more than 60 seconds in the future. |
| `exp` | integer (**required**) | Expiry, UNIX seconds. Must be an exact int with `exp > iat`. `exp <= now` means expired (validly signed): see "Grace / expiry" below. |

### Limits (exactly five keys; integer minor units; `null` = unlimited)

`limits` has **exactly** `{currency, max_monthly_gmv, max_monthly_orders,
max_deployments, max_order_gmv}`. All monetary/count caps are **integer
minor units** for INR (paise), or `null` for unlimited:

| Key | Type | Meaning |
|---|---|---|
| `currency` | string (`^[A-Z]{3}$`) | Currency the minor-unit integers are denominated in (e.g. `INR`). |
| `max_monthly_gmv` | integer or `null` | Monthly GMV cap in minor units (paise for INR). `null` = unlimited. Free fallback: `20000000` (INR 2,00,000). |
| `max_monthly_orders` | integer or `null` | Monthly completed-orders cap. `null` = unlimited. Free fallback: `500`. |
| `max_deployments` | integer or `null` | Licensed live deployments. A **deployment** is one continuously-running installation (serving continuity), identified by a pseudonymous `deployment_id`: HPA replicas, gunicorn/Celery workers, multi-zone pods, rolling updates and blue-green cutovers of the same installation are **one** deployment. Non-production environments (staging/dev/test, by validated `DJANGO_ENV`) are never counted. It is **not** `active_nodes`, hostnames, pods or process counts. Human **seats** are separate (`max_seats`, commercial only) and counted by distinct `accounts.User` PK. `null` = unlimited. Free fallback: `1`. |
| `max_order_gmv` | integer or `null` | Per-order GMV value in minor units. Accepted and preserved for contract compatibility, but **not enforced**: the metered-GMV calculation reports each order's full net value (uncapped) against `max_monthly_gmv`. `null` = unlimited. Free fallback: `500000` (INR 5,000). |

**Fail-safe rule (now enforced by the parser):** the parser enforces the exact five limit keys — a token whose `limits` is not exactly
`{currency, max_monthly_gmv, max_monthly_orders, max_deployments,
max_order_gmv}` (missing *or* unknown keys), or with a missing/invalid
`currency` (must match `^[A-Z]{3}$` exactly), a non-integer, boolean, or
negative cap value, an invalid `tier`, a missing/non-integer `iat`/`exp`,
`exp <= iat`, a non-boolean `strict_privacy`, an unknown claim, a wrong
header, or any other malformed claim — is an **invalid token** and the
client **falls back to the free-safe entitlement**
(`lic_id="bsl-community-tier"`, `tier="free"`, the free limits above,
`strict_privacy=false`). **Absent never means unlimited**; only an
explicitly present `null` means unlimited. Signers must always emit all
five limit keys with explicit integer-or-null caps.

Studio tokens are minted with all four caps `null` (plus `currency`) and
never breach caps/seats while valid.

Free fallback values, for the record: currency `INR`,
`max_monthly_gmv=20000000`, `max_monthly_orders=500`,
`max_deployments=1`, `max_order_gmv=500000`.

### Computed feature mask (not a token claim)

The client computes a `featureMask` from entitlement state; it is **not**
carried in the token and there are no per-tier masks in the token:

| Bit | Value | Meaning |
|---|---|---|
| 0 | `0x01` | **Core — always on.** Live storefront, checkout, and order operations. Entitlement code is never imported by core commerce paths, so checkout is never gated by the mask. |
| 1 | `0x02` | Exports/cohorts and date-range reporting beyond 7 days. |
| 2 | `0x04` | **Reserved; no consumer.** Staff/RBAC management is never entitlement-gated (see the RBAC rule below). |
| 3 | `0x08` | Bulk mutations. |
| 4 | `0x10` | **Reserved.** No consumer yet. Note the bit is *set* in the compliant mask (`0x1F`) even though reserved — treat it as enabling nothing in v1. |

Mask values:

- **Compliant: `featureMask = 0x1F`** (all defined bits, including the
  reserved `0x10`).
- **Degraded (after the applicable grace, or on integrity failure):
  `featureMask = 0x01`.** `0x01` means **core commerce plus all RBAC**:
  staff login, sessions, role/permission changes, deactivation and MFA
  are never in the mask. Only convenience bits (`0x02` exports,
  `0x08` bulk) may clear. A **config error never changes the mask.**
- At or above **90%** of a cap the client warns but does **not** clear
  bits (mask stays `0x1F`).

**RBAC rule:** entitlement is subtractive only. It never adds a bit,
never widens a role, never changes `ROLE_GRANT_CAPABILITY`, and never
substitutes `is_staff`. Refusing a *new staff enrollment* is a separate
predicate with its own message, not a denial of `staff.manage`.

### Status precedence and breach boundary

A beat carries one primary `state.status` plus a `breaches` array listing
every detected condition. Precedence (highest first):

1. `EXPIRED` — validly signed paid token with `exp <= now` (grace
   behaviour below still applies in-app).
2. `BREACH_SEAT_CAP` — deployment seats exceeded (breach entry
   `MULTI_DEPLOYMENT`).
3. `BREACH_FREE_CAP` — **any** GMV or completed-orders cap breach,
   including against a **paid** token's caps. (The name is historical:
   `BREACH_FREE_CAP` is the status for `GMV_EXCEEDED` / `ORDERS_EXCEEDED`
   on free *and* paid tiers alike.)
4. `COMPLIANT` — none of the above.

**Boundary rule:** a cap breach occurs only when the measured value
**exceeds** the limit (`value > limit`). Sitting exactly **at** the limit
is compliant (it draws the ≥90% near-cap warning, but no breach and no
mask clearing). The same strict-greater rule applies to seats
(`deployment_count > max_deployments`; `active_nodes` is a metric, never the cap).

### Grace timelines

| Situation | Notice | Grace | After grace |
|---|---|---|---|
| Paid license approaching expiry | 30 days before `exp` | — | — |
| Paid license expired | At `exp` | **30 days** after `exp` | Convenience degrades; RBAC/money stay |
| Free-tier over-limit (GMV / orders / deployments) | First recorded breach | **14 days** | Convenience degrades; RBAC/money stay |
| Commercial seat/deployment cap | Verified signed notice | **14 days** | Convenience degrades; RBAC/money stay |
| Free tier | None | **Never expires** | Free limits forever |
| Config error | Immediately | No countdown | Warning until fixed |

An expired-but-validly-signed token (`exp <= now`) is reported
`EXPIRED` with its paid `lic_id`/`tier` preserved. Its effective limits
fall back to the free limits immediately and `strict_privacy` is forced
**false** (rounding only ever applies to a live paid token). During the
**30-day expiry grace** the client preserves the full paid mask and warns
the operator; after grace the convenience bits clear. An integrity
failure may clear convenience bits immediately; it never clears RBAC or
money access. Grace is measured on effective now (clock-rollback safe)
and recorded durably, so a restart does not reset it.

### Error taxonomy (exactly one primary class)

| Class | Effect |
|---|---|
| `MISSING_LICENSE` | Free tier `bsl-community-tier`; free limits; never expires |
| `INVALID_TOKEN` | Treat as free; **config warning**, not integrity |
| `CONFIG_ERROR` | **No downgrade**: keep last-known-good mask; no breach, no grace consumption |
| `INTEGRITY_ERROR` | Convenience bits may clear; RBAC and money preserved |
| `EXPIRED` | Paid mask through 30-day grace, then convenience degrades |
| `CLOCK_SKEW` | Clamp to effective now; never hard-lock; rollback never extends `exp` or grace |
| `OVER_LIMIT_FREE` | 14-day grace, then convenience degrades |
| `OVER_SEAT_COMMERCIAL` | 14-day grace, then convenience degrades |
| `COMPLIANT` | Full entitlement for the tier |

`CONFIG_ERROR` is never reported as `INTEGRITY_ERROR` and never clears a
feature bit. Exceptions from the safe context builder are mapped by type,
never blanket `feature_mask = 0x01`.

## Seat-overage response

To check whether a deployment is within its deployment-seat allowance, the
receiver (once deployed — see status note above) returns a signed seat
notice inside its HTTP acknowledgement envelope:

```json
{
  "ack": true,
  "seat_overage": {
    "v": 1,
    "lic_id": "lic_example_001",
    "deployment_id": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "active": 2,
    "allowed": 1,
    "over_cap": true,
    "iat": 1789740800,
    "exp": 1790000000,
    "sig": "<base64url Ed25519 signature over the canonical object>"
  }
}
```

### Canonical signing string (unchanged)

The signature is Ed25519 over this exact canonical byte string (the nested
`seat_overage` object **without** `sig` — the `ack` envelope is not signed):

```json
{"active":2,"allowed":1,"deployment_id":"9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08","exp":1790000000,"iat":1789740800,"lic_id":"lic_example_001","over_cap":true,"v":1}
```

Canonical signing rules (this exact byte string is what gets verified):

- Keys sorted lexicographically:
  `active`, `allowed`, `deployment_id`, `exp`, `iat`, `lic_id`,
  `over_cap`, `v`.
- **No whitespace** anywhere; UTF-8 JSON encoding.
- Integers (`active`, `allowed`, `exp`, `iat`, `v`) are unquoted JSON
  numbers; `over_cap` is a JSON boolean (`true`/`false`); strings are
  JSON strings.
- The signature is **Ed25519** over those canonical bytes, encoded
  **base64url** (without padding) as `sig` inside `seat_overage`.
- The signature is accepted **only nested** as `seat_overage.sig`.
  Envelope-level signature aliases (`sig`, `signature`, or
  `seat_overage_sig` alongside `ack`/`seat_overage`) are rejected, as is a
  notice with anything other than exactly the eight notice fields plus
  that nested `sig`.
- **Verification key — distinct from the license key.** Seat notices are
  verified only with the **distinct seat-overage public key**: an explicit
  `SEAT_OVERAGE_PUBLIC_KEY` wins, the `SEAT_NOTICE_PUBLIC_KEY` alias
  applies when the primary is unset, and only when neither was configured
  at boot does the distinct **embedded fallback seat public key** apply.
  A runtime explicit empty value resolves to empty (unusable) and is an
  **integrity failure** — it never falls through to the license key. The
  license key **never** verifies seat notices.

Field meanings:

| Field | Meaning |
|---|---|
| `v` | Response contract version. `1`. |
| `lic_id` | License the seat count belongs to. |
| `deployment_id` | Deployment the response was issued for / counted from. |
| `iat` | Issued-at, UNIX seconds. |
| `exp` | Expiry of this notice, UNIX seconds. The client caches a verified notice for at most 72 hours and never past `exp` (see below). |
| `allowed` | Licensed deployment seats, as an **integer** on every emitted notice. Unlimited licenses never emit a notice at all (see below), so `allowed` is never `null` on the wire. |
| `active` | Currently counted live deployments for this license: distinct installations with serving continuity, never hostnames, pods, workers or HPA replicas. |
| `over_cap` | `true` iff `active > allowed`. |
| `sig` | Base64url Ed25519 signature over the canonical object above. |

(The `iat`/`exp` values above are illustrative only.)

**Unlimited never emits:** if `max_deployments` is `null` (unlimited —
e.g. a valid studio license), the receiver must not emit a `seat_overage`
notice for that license at all. A notice is emitted only for finite seat
allowances, and `allowed` on an emitted notice is always an integer.

### Caching: 72 hours

The client caches a **verified** seat notice for at most **72 hours**, and
never past the notice's `exp` — a cached notice past either bound must not
be trusted for seat decisions. Within that window the store operates
offline-first against the last verified notice; after expiry it tries to
refresh, and an unreachable or unverifiable refresh falls back to the
signed-compliance-snapshot path described in `docs/telemetry.md` rather
than blocking checkout. (Snapshot compliance evidence remains available
under breach via both the admin route and the admin snapshot-download
action, even though analytics/CSV exports return 402 under breach.)

## Versioning

`telemetry-v1` and license token v1 are frozen as documented here.
Changing a field, limit unit/key, mask meaning, precedence order,
canonical signing form, or cache/grace duration is a new contract version —
do not edit the v1 files in place.
