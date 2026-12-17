# Licensing & telemetry — advocate review checklist

> **Not legal advice.** This checklist records what needs review by a
> qualified advocate (and, for tax/GMV definitions, the business's CA)
> before the amended `LICENSE`, `LICENSING.md`, `docs/telemetry.md`, and
> `contracts/` are published or relied on. Nothing below is a representation
> that the current codebase already ships telemetry enforcement — the docs
> describe the contract for this feature branch and must not be published
> as describing live behaviour until the implementation has landed and been
> verified.

Sign-off box convention: `[ ]` open · `[x]` reviewed (add reviewer + date).

**Docs-mechanical status (2026-12-16, Implementer C adversarial-audit fix
pass — drafting only, no legal review is marked done by this list):**

- [x] `contracts/README.md` + `contracts/license-token-v1.example.json`
      corrected to the actual client token schema (exactly
      `{currency, max_monthly_gmv, max_monthly_orders, max_deployments,
      max_order_gmv}`; no `v`/`deployment_id`/`features` claims; computed
      `featureMask` `0x1F` compliant / `0x01` breach; fail-safe
      missing/invalid limit ⇒ invalid token → free fallback).
- [x] Air-gap snapshot key wording corrected (deployment-local Ed25519,
      `cartwright-compliance-snapshot-v1`, embedded/pre-registered key).
- [x] LICENSE para. (c) tightened to Production Use (non-production
      security evaluation preserved); future-only/version-scope sentence
      added to `LICENSE` and `cli/LICENSE` (verified byte-identical);
      `CHANGELOG.md` Unreleased entry added; `backend/docs/decisions.md`
      historical entry annotated superseded for later versions.
- [x] Not-live hedging added (`LICENSING.md`, `docs/telemetry.md`,
      `contracts/README.md`, `backend/docs/retention.md`): receiver is a
      separate feature-branch repo, `.invalid` default endpoint is a
      placeholder, 24-month retention is a product target pending counsel.
- [x] Frozen-contract baseline: `contracts/SHA256SUMS` added and hashes
      re-verified (`telemetry-v1.json`
      `df289f48445e44a5fb141f9e72835c26d75afe60f5299c799bd2609f822edaa4`,
      `telemetry-v1.example.json`
      `587666bd01a718bdd28e59ec4961a35224bfcbc51450453a16f3079c1ded3a6a`);
      frozen files unmodified.
- [x] Final alignment pass (mechanical only): backend parser now enforces
      exact header/claims/five limit keys (fail-safe ⇒ free fallback,
      `iat` required, expired fallback `strict_privacy=false`); docs
      aligned on 6h±30m due cadence with ≤5-minute check tick (300s), local
      outbox one row per deployment/period with 30-day terminal purge
      (receiver 24-month target pending counsel), snapshot canonical
      `ensure_ascii=False` UTF-8, and nested-only `seat_overage.sig`.

**Every advocate/legal confirmation box below remains `[ ]` open.**

## 1. BSL instrument

- [ ] Advocate to confirm the metering/telemetry-integrity condition is a
      permissible Additional Use Grant under BSL 1.1, including MariaDB
      Licensor Covenant 2 (Additional Use Grant "does not impose any
      additional restriction on the right granted in this License") — i.e.
      whether conditioning the *no-charge production* grant on intact
      metering is compatible with that covenant, and whether any wording
      change is needed.
- [ ] Confirm Covenant 4 ("Not to modify this License in any other way") is
      respected: this amendment changes only the Parameters (Additional
      Use Grant). Change Date (4 years per version) and Change License
      (Apache-2.0) are untouched.
- [ ] Confirm the "voids the Additional Use Grant immediately" consequence
      (LICENSE para. (c)) interacts as intended with the standard BSL
      termination paragraph ("any use in violation … will automatically
      terminate your rights … for the current and all other versions") —
      including BSL Covenant 2/termination compatibility of conditioning
      the grant on telemetry integrity. Drafting note (2026-12-16): para.
      (c) is now expressly scoped to Production Use and states that
      permitted non-production use (local development, testing, security
      evaluation, internal proofs of concept) is not prohibited, provided
      no Production Use is made of a version modified in such use; breach
      in Production Use remains subject to the Terms. **Advocate review of
      that scoping and of Covenant 2 compatibility is still required** —
      this note does not close the item.
- [ ] Confirm paid/commercial licenses need their own telemetry/seat/
      signing terms by contract (the BSL grant condition drafted here is
      scoped to the no-charge limited Production Use grant); studio
      unlimited-deployment and billing-insight telemetry must rest on the
      commercial license, not on the free grant. Agency/studio/client
      deployments remain commercial-only — confirm no free agency language
      survives anywhere (`LICENSE`, `LICENSING.md`, site copy).

## 2. Versioning and retroactivity (load-bearing)

- [ ] **Future versions only.** Drafting done (2026-12-16): an explicit
      version-scope sentence now sits in the Additional Use Grant in both
      `LICENSE` and `cli/LICENSE` (byte-identical) — paras. (b)–(c) apply
      only to versions first distributed under the amended License and not
      retroactively to prior versions — and a `CHANGELOG.md` Unreleased
      entry records the amended grant/metering condition and versioning.
      Still open: confirm release mechanics so the amended Additional Use
      Grant applies only to versions first distributed under the amended
      `LICENSE`. It must not be applied retroactively to versions already
      released under the old grant, and existing licensees' rights in those
      versions must not be represented as now including the INR/500-order
      thresholds or the telemetry condition. Concretely: tag the first
      version carrying the new grant, record in `CHANGELOG.md` which
      versions carry which grant, and never rewrite the `LICENSE`
      parameter retroactively for an already-released tag.
- [ ] Confirm Change Date handling per version remains "4 years from first
      public availability of that specific version" under both the old
      and amended grants.
- [ ] Decide and document the transition message for existing free users
      who upgrade: which version they would be accepting the new limits
      and telemetry condition under.

## 3. Free-tier thresholds — definitions to settle

- [ ] GMV definition: gross merchandise value *processed through* the
      Licensed Work — confirm treatment of cancelled/returned/refunded
      orders, discounts/coupons, shipping and taxes, partial payments,
      and failed payments. The telemetry count is "completed orders";
      confirm GMV uses the same completed-order population.
- [ ] "Completed order" definition and the calendar-month boundary
      (store timezone? UTC? payment-capture date vs order date?).
- [ ] Confirm the currency-independent threshold: INR 2,00,000 **or**
      USD 2,500 (equivalently other currencies at the live rate), one shared
      500-order cap, and that FX converts/display-equivalents only - it never
      creates a second limit. No hardcoded rate table may exist in code.
- [ ] Advocate to confirm the legal effect of crossing a threshold:
      eligibility for the no-charge grant ends, but is there any cure /
      purchase window before breach, and how does the product mechanics
      sit with the strict grant wording? Product mechanics as now
      documented: ≥90% warns only; breach only when a value **exceeds**
      its limit (exactly at a limit is compliant); on breach the computed
      mask drops `0x1F` → `0x01` (non-core degraded, checkout/core
      preserved). Align `LICENSE`, `LICENSING.md`, `docs/telemetry.md`,
      and in-product copy before launch, and confirm "exceeds" (not
      "reaches") is the intended legal trigger at the boundary.
- [ ] Confirm "at most one live storefront" and the deployment-counting
      rule match the legal intent: a deployment is one continuously-running
      installation (HPA/workers/multi-zone/rolling count once), staging/dev
      is never counted, and human seats (distinct user PK) are separate from
      `max_deployments`. `active_nodes` is a telemetry metric, not the cap.

## 4. Telemetry, privacy, and DPDP/GDPR

- [ ] Confirm lawful basis for the beat (contract/license performance),
      DPDP Act 2023 / GDPR notices, and the privacy-policy text
      (`cartwright-launch-kit/06-privacy-policy.md` draft — still a draft,
      with `[LEGAL-NAME]`, grievance officer, and retention placeholders
      to complete; no legal overclaim).
- [ ] Confirm the 12-field zero-customer-PII claim against schema v1 and
      the **implementation** before publishing: Worker must not read/store
      IP headers (`CF-Connecting-IP`, `X-Forwarded-For`, …), must reject
      additional properties, and beat logs must not capture payloads
      containing identifiers beyond `lic_id`/`deployment_id`.
- [ ] Treat `lic_id`/`deployment_id` honestly as pseudonymous identifiers
      (linkable per deployment), not as "anonymous" data.
- [ ] Cloudflare: confirm sub-processor/processor terms and the edge
      caveat wording (transient network-level IP processing is outside the
      app's control); update DPA/sub-processor list accordingly.
- [ ] Confirm the **24-month product target pending counsel** for
      beat-aggregate retention (docs/retention.md/privacy draft wording
      unified to that phrase) against billing-dispute, tax, and
      minimisation needs; settle the number, then align privacy policy,
      `backend/docs/retention.md`, and Worker deletion jobs to it. The
      receiver is not live until deployed, so no retention clock is running
      on live data yet.
- [ ] Confirm `strict_privacy` rounding (nearest Rs 10,000 / nearest 100
      orders, half-up) is acceptable where the Licensor might later rely on
      beats for cap/billing evidence — rounded beats cannot prove exact
      figures.
- [ ] Air-gapped signed compliance snapshot: confirm evidentiary handling,
      submission channel, and retention for offline deployments. Key facts
      as corrected in docs (2026-12-16): format
      `cartwright-compliance-snapshot-v1`, signed by a **deployment-local**
      Ed25519 key (private key never leaves the deployment; public key
      embedded in the snapshot), signature over the canonical payload;
      verifier uses the supplied/embedded deployment key, **not** the
      license-token public key; trust requires the deployment key to be
      pre-registered/out-of-band bound — advocate/ops to confirm that
      pre-registration flow and who may register keys.

## 5. Token/signing operations

- [ ] Signing-key custody, rotation, revocation, and compromise plan for
      the Ed25519 license-token and seat-response keys (**distinct keys —
      the seat key never defaults to / is never verified by the license
      key**: explicit `SEAT_OVERAGE_PUBLIC_KEY`/`SEAT_NOTICE_PUBLIC_KEY`
      wins, truly-unset uses the distinct embedded fallback seat key,
      runtime explicit empty is an integrity failure; private key never
      in repo/app; public-key rollover for shipped clients).
- [x] **Mechanical alignment done (2026-12-16, docs vs Backend A parser) —
      not a legal confirmation.** Implementation now matches the corrected
      contract in `contracts/README.md`: parser enforces exact header
      (`alg=EdDSA`, `typ=JWT`), exact claims `{lic_id, tier,
      limits:{currency, max_monthly_gmv, max_monthly_orders,
      max_deployments, max_order_gmv}, strict_privacy?, iat, exp}` with
      `iat` required (no `v`/`deployment_id`/`features` claims; integer
      minor units, `null`=unlimited, missing/invalid limit keys ⇒ invalid
      token ⇒ free fallback); computed `featureMask` `0x1F` compliant
      (including the reserved `0x10` bit being set with no consumer) /
      `0x05` after grace (convenience only, never RBAC); 30-day expiry grace
      preserving the full `0x1F` mask and a 30-day renewal notice; 14-day
      breach grace,
      expired tokens falling back to free limits with
      `strict_privacy=false`; `BREACH_FREE_CAP` for any GMV/order cap
      breach including paid tokens; breach only on *exceeding* a limit;
      `strict_privacy` live-paid-token only; seat signature accepted only
      nested as `seat_overage.sig`, notices only for finite allowances
      (`allowed` integer on emitted notices, unlimited never emits);
      precedence `EXPIRED > BREACH_SEAT_CAP > BREACH_FREE_CAP >
      COMPLIANT`; seat canonical signing string unchanged; 72-hour
      verified-notice cache. Any change is a contract-version change.
      (Legal effect of these mechanics remains for the advocate boxes in
      §§1–4.)
- [ ] Confirm degradation behaviour never disables checkout for licensed
      core use, including in grace/expiry, and that user-facing copy does
      not overstate legal consequences.

## 6. Pre-publication checks

- [ ] Grep the whole doc set and site copy for the old wording
      ("USD 2,500", "100 orders", "100 completed orders") so nothing
      operational contradicts the INR 2,00,000 / 500 orders / one-storefront
      grant. Dated historical decision records (e.g. the 2026-12-12 entry
      in `backend/docs/decisions.md`) may legitimately retain the old
      wording as history for versions released under it — annotate rather
      than rewrite them (the 2026-12-12 entry in
      `backend/docs/decisions.md` is now annotated superseded for later
      versions). The root `LICENSE` and its mirror `cli/LICENSE` must stay
      byte-identical (verified 2026-12-16).
- [x] Verify frozen hashes (mechanical, 2026-12-16):
      `contracts/telemetry-v1.json` and
      `contracts/telemetry-v1.example.json` unchanged by docs work;
      baseline recorded in `contracts/SHA256SUMS`. (Re-verify at release
      time.)
- [ ] Implementation verification (owned by the feature implementers, not
      this checklist): heartbeat due cadence 6h ±30m on a ≤5-minute check
      tick (300s), local outbox one row per deployment/period with 30-day
      terminal purge, 5s timeout silent failure, Worker header handling,
      signed-snapshot export (canonical `ensure_ascii=False`), and token
      verification tests all pass before any doc says telemetry "ships"
      (receiver deployment still separate — see §4/§6 not-live hedging).
- [ ] Record advocate reviewer, date, and any wording changes they require
      in `backend/docs/changes.md` per repo convention.
