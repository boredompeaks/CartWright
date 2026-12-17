# Changelog

All notable changes to Cartwright are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). The per-task engineering ledger is
`backend/docs/changes.md`; `RELEASING.md` describes the release process.

## [Unreleased]

### Changed

- fix(api): legacy `/api/...` `Deprecation` header now uses the RFC 9745 sf-date form (`@1814313600`, removal 2027-06-30) (#79).
- licensing: amended the BSL 1.1 Additional Use Grant **for versions first
  distributed under the amended `LICENSE` only (not retroactive to prior
  versions)**: free limited Production Use is at most INR 2,00,000 GMV per
  calendar month or 500 completed orders per calendar month (whichever is
  reached first), at most one live storefront, individual/single-brand
  own-goods only, subject to a built-in metering/license-verification/
  telemetry-integrity condition for Production Use (non-production use,
  including security evaluation, is preserved). Telemetry/token contracts
  are documented in `contracts/README.md` and `docs/telemetry.md`;
  advocate review of the amended grant is still pending (see
  `docs/licensing-telemetry-checklist.md`). The receiving telemetry Worker
  is a separate service on a feature branch and is not live until deployed.

## [0.1.0] - 2026-12-13

First tagged, source-available baseline. Licensed under the Business Source
License 1.1, converting to Apache 2.0 on each version's Change Date.

### Added

- Headless commerce API on Django 6.1 / DRF: catalog with variants, session
  cart, checkout, coupons, orders with an explicit state machine, shipping,
  returns, refunds and an audit trail.
- Swappable payment-provider seam (`ProviderAdapter`) with a Razorpay adapter
  and a boot-time adapter check.
- Payment webhook ingestion with `PaymentEvent` replay defence, capture
  reconciliation, held captures and a scheduled drain.
- Stock reservations with available-to-sell enforcement and a single
  `commit_order_sale` writer shared by the verify view and the webhook.
- After-commit lifecycle hook registry for integrations.
- Refund reservations, failure taxonomy and a reservation sweep.
- JWT accounts, email verification, TOTP-protected admin, and
  capability-based staff authorization with MFA-required capabilities.
- Notification outbox drained by Celery workers/beat; PostgreSQL as the
  authoritative engine with a development-only SQLite fallback.
- Next.js 16 storefront deployed to Cloudflare via OpenNext.
- `cartwright-cli`, the thin PyPI launcher for the versioned container.
- Business Source License 1.1 with an Apache 2.0 Change License.
