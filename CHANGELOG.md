# Changelog

All notable changes to Cartwright are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). The per-task engineering ledger is
`backend/docs/changes.md`; `RELEASING.md` describes the release process.

## [Unreleased]

### Fixed

- fix(accounts): track email verification separately from account status. Run migrations before the new code. Accounts registered while the previous release is still serving, or with no recorded sign-up, are activated by staff.
- fix(orders): adding a coupon in Django admin saves it; editing one no longer overwrites a redemption committed during the save.

### Added

- feat(accounts): per-user staff API keys (`Authorization: Api-Key`) for the admin and catalogue API, created in the admin with MFA, with `Idempotency-Key` required on every write made with a key. Run migrations before the new release serves traffic. See `backend/docs/api-keys.md`.
- feat(orders): GST tax invoice PDFs, created when an order ships (`issue_gst_documents`, every minute under Celery beat), for the order's owner, account or guest (`GET .../orders/<id>/invoice/`) and from the order admin. Set the address and GSTIN under Invoice settings; run migrations.
- feat(orders): GST credit note PDFs, created when a refund settles, or when a cash on delivery parcel is refused, returned or cancelled (`GET .../orders/<id>/credit-note/` and the order admin); run migrations.
- feat(ops): Prometheus metrics on an unpublished `:9808` listener (web and Celery worker), load alerts and Grafana panels; `/health/` gains `load` and the staff health detail gains `pressure`.

### Changed

- Require a unique secret key outside local use: the app no longer starts when `DJANGO_SECRET_KEY` is missing, shorter than 32 characters or a published value, or when `TOTP_ENCRYPTION_KEY`, a gateway or courier webhook secret or the challenge secret holds an example value, or when `DJANGO_DEBUG=true` in production. See "Upgrading" in `README.md`.
- fix(ops): search is shed before cart and checkout. Waiting requests are served money, auth, cart, listing, then search; search never takes the last general slot unless it is the only one; no waiting request holds the last free thread; the default is 6 web threads; `ADMISSION_SEARCH_WAIT_MS` (0 to 600, default 250) is an optional override. The product listing retries one shed read and keeps the previous results meanwhile.
- feat(ops): web and Celery concurrency size themselves from PostgreSQL's connection limits, cores and memory; `GUNICORN_*` and `CELERY_WORKER_CONCURRENCY` are optional overrides.
- fix(ops): `migrate` waits at most 200 ms for a table lock and retries with backoff, so a release no longer stalls cart, checkout and catalogue behind a long query.
- perf(products): bulk stock adjustments write in bulk and hold row locks briefly. The admin "Adjust stock" action now takes at most 100 products at a time.
- fix(products): the catalogue refuses a `search` term over 100 characters with a 400.
- perf(products): catalogue search uses one indexed branch per match, and slow or canceled searches open their own breaker instead of the browsing one. It no longer matches typos of words found only in descriptions, and descriptions no longer affect result order. One mistyped word of a long product name still finds the product, but only when the search otherwise matches nothing. A substring search for a word in most product names is slower than before when ordered by name or price. A null byte in a catalogue filter or a text value is a 400, not a 500 (JSON fields excepted).
- fix(cart): sign-in no longer deadlocks with product deletes or SKU edits and no longer fails when the cart merge has to wait (the merge finishes on a later cart request or sign-in). A busy cart line no longer fails or slows a captured payment. Each order now records the cart units it took, so only those are removed. Cash-on-delivery items leave the cart when the order is placed, not at delivery. Run migrations before the new code; Celery beat retries pending cart cleanup.
- chore(api): the legacy `/api/...` mount is gone, so its `Deprecation`/`Sunset` headers and migration census log are removed with it; the already-emailed restock-unsubscribe alias and the refresh cookie's `/api/` path stay (#79).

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
