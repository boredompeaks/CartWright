# Specification contracts — normative addendum (GH-119)

This is the in-repo text of record for the contracts GH-119 found missing or
non-normative. The 5,734-line product specification is not versioned in this
checkout; requirement IDs below are the ones the repository's compliance and
run ledgers already use for that specification. Until these clauses are folded
into it, this addendum fills only the gaps named in GH-119. Existing normative
requirements are preserved by reference, not restated, and a later merge into
the specification MUST NOT silently weaken a rule stated here.

Clause IDs `SC-1`..`SC-6` are stable: an implementation test should cite the
clause it satisfies. **MUST / MUST NOT / SHOULD / MAY** are normative. A
*verified provider event* means a delivery whose provider signature has been
verified, or an equivalent server-to-server provider read; a client callback is
never verification.

## Traceability

| Clause | Existing requirement IDs it completes | Related records |
|---|---|---|
| SC-1 Capture exception process | R-11.6, R-11.10, R-11.13, R-12.7, R-12.8, R-12.9, R-21.2.7, R-21.2.9 | GH-86, GH-105, GH-106 |
| SC-2 Tax, currency, invoicing | R-8.11, R-16.4, R-16.5, R-21.2.3, SPEC-3-12, SPEC-6-11 | GH-84 |
| SC-3 Idempotency keys | R-9.5, R-11.14, R-11.19, R-21.2.6, R-1.13 | GH-82 |
| SC-4 Progressive delivery | R-11.16, R-22.14, R-22.23, R-22.24, R-22.29, R-22.36 | SPEC-2-08, SPEC-22-03 |
| SC-5 Payment/refund edges | R-10.1, R-11.9, R-11.17, R-11.18, R-11.19, R-21.2.9 | GH-86, GH-106 |
| SC-6 Operational privacy | R-17.23, R-17.29, R-17.31, R-17.32, R-17.33, R-22.8, R-22.9 | GH-61, GH-62 |

## SC-1 — Post-capture exception process

**Preserved, not restated:** idempotency, reservations, delayed confirmation,
duplicate-delivery handling and manual reconciliation (R-11.6, R-12.2–R-12.9).

- **SC-1.1 Capture evidence precedes every other decision.** A verified capture
  MUST open exactly one exception record per provider payment id, binding the
  order, gateway payment id, captured amount/currency, provider event id and
  provider timestamp. Reservation expiry, a refused verify or a commit failure
  MUST NOT discard that evidence or make the order look unpaid.
- **SC-1.2 Expiry never erases money.** An expiry sweep MUST skip a reservation
  whose order has verified capture evidence. If stock has already lapsed, the
  sweep opens the SC-1.1 exception instead of silently releasing the order back
  to unpaid/pending.
- **SC-1.3 Commit is atomic and refusal is recorded.** The sale commit MUST be
  one transaction. If stock, coupon, reservation or lifecycle preconditions
  fail after capture, the sale writes roll back; before the caller is answered,
  the capture evidence and refusal are committed in their own transaction. A
  later retry MUST reach the same refusal, not a second sale attempt.
- **SC-1.4 Refund-on-stockout is the compensation trigger.** Any capture-path
  refusal (stockout, invalidated coupon, commit failure, expired reservation)
  MUST create exactly one compensation request for the full captured amount
  through the existing refund seam. Its idempotency key MUST be deterministic
  from the gateway payment id, so verify, webhook and retry paths collapse onto
  one refund. Refund admission for this path requires verified capture
  evidence; it MUST NOT require the order to be marked captured first, and it
  MUST NOT loosen the ordinary unpaid-order refund refusal.
- **SC-1.5 Requested is not completed.** The order reaches a terminal refunded
  state only on provider refund confirmation (R-21.2.9). A failed provider
  refund MAY retry with the same key up to 5 attempts over 24 hours; after that
  it stops automatic retries, raises an operator alert and remains visibly
  pending manual review. No retry may create a second gateway refund.
- **SC-1.6 Late deliveries converge.** A capture webhook arriving after a local
  refusal follows SC-1.4. Provider event-id deduplication (SC-5.4) and the
  refund key make concurrent verify/webhook/expiry triggers produce one refund.
- **SC-1.7 Reconciliation stays read-only.** The reconciler reports the
  divergence until the refund is provider-confirmed and alerts with order id,
  gateway payment id, amount and exception state; it never moves money itself.

**Acceptance:** a captured-then-stockout order ends with one full refund row and
a terminal refunded state after provider confirmation; the same capture
replayed through verify and webhook yields one refund; an expired order with no
capture yields no refund; refund-requested never equals refund-completed.

**Implementation anchors:** `backend/orders/webhooks.py`,
`backend/orders/refunds.py`, `backend/orders/tests.py`,
`backend/tests/test_e2e_concurrency.py`,
`backend/ops/management/commands/reconcile_payments.py`.

## SC-2 — Tax, currency and invoicing

**Preserved, not restated:** jurisdiction settings, tax-inclusive/exclusive
display, a single rounding policy, currency stored beside amounts, and the
principle that not all currencies have two decimals (R-8.11, R-16.4, R-16.5,
SPEC-3-12). This section supplies the missing normative maths and documents.

- **SC-2.1 Place of supply.** For shipped goods the place of supply MUST be the
  destination country and, where applicable, region/state from the delivery
  address; the billing address MUST NOT decide tax. For collection/pickup it is
  the seller location. A destination outside every configured taxable
  jurisdiction yields zero tax with reason `out_of_scope`; an incomplete
  destination MUST block tax calculation rather than guess. The resolved
  jurisdiction and rate MUST be snapshotted on the order so later setting
  changes cannot rewrite history.
- **SC-2.2 Tax arithmetic.** For a tax-exclusive line, tax is
  `net × rate`; for a tax-inclusive line, `net = gross / (1 + rate)` and
  `tax = gross − net`. Rounding is `ROUND_HALF_EVEN` at the currency exponent,
  applied once per line, and the order tax is the sum of rounded lines. Shipping
  uses the destination's standard rate unless a shipping tax category is
  configured. Discounts are allocated across lines before tax. No binary float
  may enter a tax or total calculation.
- **SC-2.3 Exponent map.** The implementation MUST use the following ISO-4217
  exponent map for the currencies it accepts and MUST reject an unlisted code at
  configuration time rather than assuming two decimals. Gateway amount is
  `total × 10^exponent` and MUST be an exact integer; a non-representable amount
  is refused.

| Exponent | Currency codes |
|---|---|
| 0 | CLP, ISK, JPY, KRW, VND |
| 2 | AED, AUD, CAD, CHF, CNY, EUR, GBP, HKD, INR, NZD, SAR, SGD, USD, ZAR |
| 3 | BHD, KWD, OMR, TND |

- **SC-2.4 Invoice.** An invoice MUST be immutable once issued and carry:
  unique seller/fiscal-year invoice number; order and payment references; issue
  date; seller identity and tax registration; buyer name and delivery address;
  place of supply; currency and exponent; tax-inclusive flag; line snapshots
  (SKU, name, quantity, unit net, tax rate, tax amount, gross); shipping and
  discount lines; net/tax/gross totals; and captured amount. Invoice generation
  is idempotent per order. A correction is a credit note, never an edit.
- **SC-2.5 Credit note.** A credit note MUST reference its original invoice and
  refund, carry its own unique number, reason, issue date, the same currency and
  exponent, and the credited line/tax amounts. Cumulative credit notes MUST NOT
  exceed the invoice gross, and a credit note is idempotent per refund.
- **SC-2.6 Historical reproducibility.** Rate, jurisdiction, exponent and
  rounding mode are order snapshots. A later rate/currency/settings change MUST
  leave existing invoices, credit notes, refunds and captured-amount checks
  unchanged.

**Acceptance:** inclusive and exclusive prices for the same rate reconcile to
the same gross; line rounding is half-even and totals equal the sum of lines;
a JPY amount has no minor units and a gateway amount is exact; an unlisted
currency is refused; an invoice and a partial credit note can be produced from
one order, and cumulative credit cannot exceed it; captured amount equals order
total for every currency.

**Implementation anchors:** `backend/common/money.py`,
`backend/orders/models.py`, `backend/orders/views/checkout.py`,
`backend/orders/tests_returns.py`, `backend/orders/tests_refunds.py`.

## SC-3 — Idempotency-key semantics

**Preserved, not restated:** a keyed checkout may not create duplicate orders,
the `(user, key)` and `(guest_email, key)` uniqueness authorities, the refund
`(order, key)` authority, and the 128-character key ceiling (R-11.14, R-21.2.6,
R-11.19).

- **SC-3.1 Scope.** The key namespace is
  `(operation, actor_kind, actor_id, key)`, where actor is the account id or the
  canonicalized guest email. The same key under another actor or operation is
  independent. Keys are 1–128 printable ASCII characters; blank means no key,
  and an over-long or non-printable key is refused before any side effect.
- **SC-3.2 TTL.** A successfully bound key lives with the order/refund it
  created and is never reused while that record is retained. A submission that
  fails before creating a record MUST NOT burn the key; a corrected retry may
  use it. Idempotency records share the financial retention schedule (SC-6.1).
- **SC-3.3 Fingerprint.** The first request stores a fingerprint of the
  operation and the outcome-relevant payload: canonical actor, cart line
  product/variant ids and quantities, coupon, delivery fields and, for a guest,
  canonical email. Volatile headers and the key itself are excluded. The
  fingerprint is evidence, not a second unique key.
- **SC-3.4 Replay.** A same-scope/same-key replay returns the original order
  and performs no second order, audit, email, stock, coupon or payment effect.
  The first successful response is 201; a replay is 200 with the original order
  identity. Where the fingerprint differs, the original order is still
  returned for an account checkout (the existing contract), and an
  `idempotency.fingerprint_mismatch` audit row MUST record the key and both
  fingerprints without payload PII. A mismatch MUST NOT create a new order.
- **SC-3.5 Concurrent loser.** For simultaneous same-scope requests, exactly
  one creates the record. The loser waits for the winner's commit and replays
  the winner's result; it MUST NOT answer 500, create a second order or expose a
  different response. If the winner fails before creating anything, the loser
  may become the winner.
- **SC-3.6 Guest recovery.** A guest replay requires the same canonical email
  and fingerprint; a mismatch is refused without revealing whether the order
  exists. The raw guest token is disclosed only in the original 201 response,
  never on a keyed replay. A lost original response is recovered by a
  single-use, short-lived claim sent to the canonical email, not by key replay
  alone.
- **SC-3.7 Refund keys.** Refund idempotency uses scope `(refund, order, key)`
  and fingerprint `(amount, reason, line allocation)`. Same key/same
  fingerprint replays the original refund; same key/different fingerprint is a
  409 conflict and moves no money.

**Acceptance:** a failed validation does not burn a key; a keyed replay across
sessions creates one order and one audit row; payload drift creates no second
order and leaves a mismatch audit row; two concurrent same-key submissions
produce one order and identical outcomes; a guest replay never returns the
token; a lost guest token needs the emailed claim; a refund key cannot be
reused for a different amount.

**Implementation anchors:** `backend/orders/test_idempotency.py`,
`backend/orders/tests_guest.py`, `backend/orders/tests_refunds.py`,
`backend/orders/views/checkout.py`, `backend/orders/refunds.py`.

## SC-4 — Progressive-delivery controls

**Preserved, not restated:** the code/release rollback procedure, the existing
metric/alert inventory and performance targets (R-22.23, R-22.14, SPEC-2-08).
This section adds the missing promotion and rollback contract.

- **SC-4.1 Capability flags.** Every new checkout/payment/refund/privacy
  behaviour ships behind a named server-side flag, default off, changeable
  without a code deploy, with an audited actor/time/value. Flag evaluation is
  per request; for an order, the decision is snapshotted at creation so an
  in-flight order cannot change behaviour mid-lifecycle. Money-critical flags
  are never enabled for an existing order by a background sweep.
- **SC-4.2 Shadow comparison.** A replacement read/calculation path MUST be
  able to run in shadow: old and new results are compared after normalisation,
  only the old result is applied, and the new path performs no writes and no
  external calls. Comparison output carries a mismatch count and reason, never
  payload PII. Any money mismatch blocks promotion; total mismatches MUST stay
  below 0.1% and every mismatch MUST be explained.
- **SC-4.3 Canary cohort.** Cohorts are deterministic and sticky:
  `HMAC(flag_key, order_or_actor_id) mod 100`, so the same subject stays in the
  same cohort. Stages are 1% → 10% → 50% → 100%. Each stage lasts at least 60
  minutes and covers at least 100 eligible checkouts, whichever is longer.
  Assignment is recorded on the order.
- **SC-4.4 Promotion gate.** A stage promotes only when all of the following
  hold for its full window: zero duplicate orders/charges; zero
  captured-versus-order-total mismatches; zero unexplained shadow mismatches;
  checkout 5xx rate below 0.5%; payment-verify p95 at or below 800 ms; webhook
  processing p95 at or below 500 ms; no new error class; refund/compensation
  failures at zero. Low traffic extends the window rather than lowering the
  threshold.
- **SC-4.5 Rollback criteria.** Rollback is automatic and immediate on any
  duplicate charge/order, any money mismatch, or any cross-customer data
  exposure. It also triggers when checkout 5xx exceeds 2% for 5 minutes with at
  least 50 requests, payment-verify p95 exceeds 1500 ms for 10 minutes, or
  webhook p95 exceeds 1000 ms for 10 minutes. Rollback disables the flag for
  new assignments only; in-flight orders keep their snapshot and, where mixing
  versions would be unsafe, go to manual review rather than being replayed
  under the other version.
- **SC-4.6 Event schema versioning.** Every provider, domain and outbox event
  carries an integer `schema_version`. Consumers MUST accept the current and
  previous version and MUST quarantine an unknown version instead of applying
  it. A breaking change requires a new version and a dual-read/dual-publish
  migration window; additive optional fields do not. Replay identity includes
  the provider and schema version (SC-5.4).

**Acceptance:** a flag change leaves in-flight orders on their original path;
shadow mode can be proven write-free; cohort assignment is stable across
processes; a synthetic duplicate charge or money mismatch forces rollback
without waiting for the window; an unknown event schema version is recorded but
not applied.

**Implementation anchors:** `backend/docs/deploy-runbook.md`,
`backend/common/notifications.py`, `backend/orders/webhooks.py`,
`backend/ops/services.py`, `backend/config/settings.py`.

## SC-5 — Payment and refund edge semantics

**Preserved, not restated:** partial refunds, return-to-refund audit linkage,
provider event-id uniqueness, and "refund requested" never equalling "refund
completed" (R-11.9, R-11.17, R-11.18, R-21.2.9).

- **SC-5.1 Chargebacks.** A verified dispute event moves the payment to
  `disputed`; it is not a refund and MUST NOT be recorded as money returned.
  The disputed amount is not refundable while the dispute is open. A won
  dispute restores the prior captured state and refundable amount; a lost
  dispute records a terminal chargeback loss and reduces the refundable
  ceiling. Refunds plus chargeback losses plus open disputes MUST NOT exceed
  the captured amount. A chargeback after a refund is recorded against the
  remaining captured amount, never as a second money movement.
- **SC-5.2 Out-of-band refunds.** A refund initiated at the provider is
  admitted to the local ledger only from a verified provider refund event, and
  is keyed by provider refund id. It MUST bind to the order/payment, carry the
  provider amount/currency, respect the refundable ceiling and be idempotent.
  An unmatched event is recorded for reconciliation and moves nothing; it is
  never guessed onto an order from amount alone.
- **SC-5.3 Partial-refund allocation.** Every refund stores its line/tax
  allocation. Allocation is proportional to each line's remaining refundable
  gross (including its share of shipping and discount), using largest-remainder
  rounding at the currency exponent, ties by ascending line id, with any final
  residual assigned to the last line. The allocation sums exactly to the refund
  amount, and cumulative allocated refunds per line MUST NOT exceed that line's
  captured gross. Allocation uses SC-2 snapshots, so settings changes cannot
  alter a later refund.
- **SC-5.4 Canonical replay identity.** Provider event identity is
  `(provider, merchant_account, event_id)`; capture identity is
  `(provider, gateway_payment_id)`; refund identity is
  `(provider, gateway_refund_id)`. These identities are unique independent of
  event type or delivery endpoint. A raw payload hash is forensic evidence, not
  replay identity. Missing/blank event ids are refused before processing.
- **SC-5.5 Event ordering.** Per payment, events apply in provider sequence
  order when supplied, otherwise by provider `created_at` then event id. A late
  event MAY add evidence or settle a pending refund but MUST NOT move a
  terminal state backwards or overwrite a newer state. Reordered capture,
  refund and dispute deliveries MUST converge to the same ledger as ordered
  delivery.
- **SC-5.6 Return linkage.** A return/refund request links to its refund row
  and provider refund id. Approval, initiation and completion are distinct
  states; only provider confirmation completes it, and the audit trail retains
  the request, actor, reason, allocation and provider evidence.

**Acceptance:** a lost dispute blocks the disputed amount and a won dispute
restores it; a provider-dashboard refund is recorded once and cannot exceed the
captured balance; a three-line partial refund with a rounding residual
allocates exactly and never over-refunds a line; refund-before-capture and
capture-before-refund deliveries converge; duplicate provider refund ids create
one row.

**Implementation anchors:** `backend/orders/state.py`,
`backend/orders/refunds.py`, `backend/orders/webhooks.py`,
`backend/orders/tests_refunds.py`, `backend/orders/tests_returns.py`.

## SC-6 — Operational privacy

**Preserved, not restated:** the field-purpose register, account tombstoning,
no card/CVV storage, no email/phone/address/full-name in logs, and the
username-in-audit decision in `backend/docs/retention.md` (R-17.29, R-17.32,
R-17.33). This section adds the missing concrete schedule and handling rules.

- **SC-6.1 Retention schedule.** The defaults below are normative; a
  deployment MAY lengthen them through configuration, and a legal hold suspends
  disposal for named records. "Dispose" means delete or irreversibly anonymize
  while preserving non-personal financial aggregates.

| Data class | Minimum retention | Disposal / bound |
|---|---|---|
| Orders, items, refunds, invoices, credit notes and financial audit events | 72 months from the annual-return deadline for INR/India deployments; the equivalent statutory period configured per jurisdiction elsewhere | Dispose at window end unless a legal hold applies; this is the existing CGST benchmark in `backend/docs/retention.md`, not a new code constant |
| Authentication/security audit events and login identifiers in audit detail | 400 days | Delete; retained only for abuse investigation and accountability |
| Application/request logs | 30 days | Rotate and delete; no secret, token, card datum or delivery address |
| Redacted provider-event projection (SC-6.2) | Same window as the related financial record | Delete with it |
| Guest-order token hash | Life of the guest order | Delete with the order; raw token is never stored |
| Verification/reset tokens and sessions/carts | Existing framework expiry | No separate archive |

- **SC-6.2 Webhook payload minimisation.** The raw body is used in memory for
  signature verification and is NOT persisted. The stored event projection is
  an allowlist: provider, merchant account, event id/type, schema version,
  provider timestamp, order/payment/refund ids, amount/currency, status and
  outcome. Card data, CVV, bank details, signature header, customer name,
  email, phone, address and free-text notes are excluded. An invalid-signature
  row keeps only the fixed reason and a bounded delivery-id prefix, as today.
- **SC-6.3 Token hashing.** Bearer/retrieval tokens (guest order tokens, claim
  tokens, API tokens) MUST be stored only as SHA-256 hashes with a unique index
  on the hash; the raw value is shown once at mint and compared in constant
  time. MFA TOTP secrets remain encrypted with the existing authenticated
  `EncryptedCharField`/`TOTP_ENCRYPTION_KEY` mechanism; they are never logged
  or exported.
- **SC-6.4 Encryption at rest.** Provider secrets and encryption keys come from
  the environment/secret manager and never from the database. Database volumes
  and backups MUST be encrypted at rest by the deployment, and ciphertext for
  field-level encryption MUST carry a key id so rotation is possible. Key
  material never appears in logs, audit rows, exports or error messages.
- **SC-6.5 Key rotation.** Data-encryption and webhook keys rotate at least
  every 12 months and immediately on suspected compromise. Rotation deploys a
  new key id, decrypts with old or new, re-encrypts on the next write, and
  retires an old key only when no ciphertext references it. `SECRET_KEY`
  rotation is a separate maintenance operation because it invalidates sessions
  and signed tokens; it MUST be announced, not done silently.
- **SC-6.6 Erasure boundary.** Account erasure keeps its existing tombstone
  behaviour and does not delete financial rows inside their retention window
  (R-17.33). A later order-deidentification operation MAY blank delivery PII
  only after that window, and must leave amounts, currency, tax and gateway
  references reconcilable.

**Acceptance:** a stored provider event contains only the allowlisted fields
and no raw body; a guest token is looked up by hash and the raw token is not
recoverable from the database; old-key ciphertext remains readable during
rotation and old keys cannot be retired early; disposal runs against the
schedule and skips legal holds; erasure leaves in-window financial records
reconcilable and removes account PII as before.

**Implementation anchors:** `backend/docs/retention.md`,
`backend/common/fields.py`, `backend/orders/webhooks.py`,
`backend/orders/models.py`, `backend/accounts/services.py`,
`backend/docs/deploy-runbook.md`.