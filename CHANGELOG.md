# Changelog

All notable changes to Cartwright are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). The per-task engineering ledger is
`backend/docs/changes.md`; `RELEASING.md` describes the release process.

## [Unreleased]

## [1.1.0] - 2026-12-31

By SemVer the breaking changes below call for a major version; this release is
1.1.0 as a one-time exception, because nobody runs 1.0.0 in production, and
SemVer applies strictly from here on.

### Breaking changes

Check API clients, scripts and custom gateway adapters against this list before
upgrading. Where only an error `code` changed, match the new one: the `error`
text, `details` and HTTP status are as before. What to do for each code is in
the [table of codes](backend/docs/api-contract.md#error-codes).

- Missing `Idempotency-Key`: `validation_error` is now `idempotency_key_required`.
- Key reused for another request: `conflict` is now `idempotency_key_reused`.
- Payment still being created: `conflict` is now `request_in_progress`.
- Refund still in progress or superseded: `conflict` is now `request_in_progress`.
- Lock timeout or deadlock: `conflict`, `unavailable` or `server_error` is now `busy`.
- Not enough stock: `validation_error` or `conflict` is now `out_of_stock`.
- Item no longer on sale, at checkout: `validation_error` is now `item_unavailable`.
- Cart changed during checkout: `conflict` is now `cart_changed`.
- Coupon refused: `validation_error` or `conflict` is now `coupon_refused`.
- Address or shipping method not served: `validation_error` is now `shipping_unavailable`.
- Total above the cash on delivery limit: `validation_error` is now `cod_unavailable`.
- Payment taken but the order not filled: `conflict` is now `payment_held`.
- Second factor needed: `validation_error` or `permission_denied` is now `mfa_required`.
- Wrong or expired MFA code: `validation_error` is now `mfa_code_invalid`.
- API key refused: `permission_denied` or `not_authenticated` is now `api_key_refused`.
- API key revoked while it was refunding: `conflict` is now `api_key_refused`.
- API key over its refund limit: `validation_error` or `conflict` is now `api_key_limit`.
- Refund refused by the gateway: `conflict` is now `refund_failed`.
- Refund outcome unknown (502): `server_error` is now `refund_unclear`.
- Earlier refund or refund request still open: `conflict` is now `refund_pending`.
- More than the refundable balance: `conflict` is now `refund_over_balance`.
- Refund attempt closed: `conflict` is now `refund_attempt_closed`.
- A refund the gateway has not processed yet was recorded as paid (201). It now
  answers 202 with `refund.status` `pending`: treat only `processed` as refunded.
- Refund amounts (`amount`, `refunded_total`, `refundable_remaining`) and
  `amount_in_rupees` were numbers such as `250.0`. They are now strings such as
  `"250.00"`: parse them. Requests accept both.
- A refund `Idempotency-Key` resent with another amount or reason could return
  the first refund. It is now refused (409): use a new key for a new refund.
- `Idempotency-Key` on refunds and the other write routes that accept API keys
  must now be 1 to 128 letters, digits and `. _ : -` (a UUID works), and a keyed
  request body must be a JSON object or a form upload.
- Those routes, apart from `bulk-price` and `bulk-stock`, ignored `dry_run` and
  wrote. They now refuse it (400): remove it. A body they cannot parse is now a
  400 or 415.
- API keys made in 1.0.0 could issue refunds and delete products. They no longer
  can: create a key with the `refunds.create` scope to refund, and delete
  products signed in. Their other uses keep working until they expire.
- API keys could refund without `amount` and fulfil without `to_status`. Both
  are now a 400: send them.
- An API key could make 120 requests a minute in all. It can now make 120 reads
  and 60 writes: slow down bulk scripts.
- `GET admin/orders/` ignored unknown query names. Some now filter the list and
  the rest are a 400: send only documented ones.
- `GET admin/audit-log/` answered an impossible date or a misspelt filter with a
  list. It is now a 400: fix the parameter.
- Staff enrolled a first authenticator with username and password. `mfa/setup/`
  and `mfa/confirm/` now also need an `enrollment_token`, which an admin issues
  from the staff user page. Enrolled accounts need no change.
- "Trust this device" from 1.0.0 no longer applies: enter a code once more.
- Schema, for generated clients: `TokenRefresh` is now `TokenRefreshRequest` and
  `TokenRefreshResponse`; `Order.coupon` and `Order.shipping_method` are now
  nullable; `Order.guest_token` and both `refresh` fields are now optional.
  Regenerate the client.
- Custom gateway adapters: `create_refund` returned the refund id. Return a
  `RefundRecord` instead, or the refund stays pending until `fetch_refund`
  reports its status. To resend a lost refund, also provide
  `list_refunds_for_payment`
  ([INTEGRATION.md](INTEGRATION.md#how-to-extend)).
- The `full` monitoring profile ran on older Docker. It now needs Docker Engine
  25.0 or newer.

### Added

- Any active staff member can turn on two-factor, so roles that do not require
  it (such as `catalogue`) can create API keys. An admin issues the enrollment
  token as for other staff. An account with an active device is asked for its
  code at every sign-in, whatever its role; a former staff member who still has
  one signs in on the staff sign-in page until an admin resets it. Replacing a
  device keeps two-factor on: sign-in waits until the new one is confirmed or an
  admin resets the account. `mfa/status/` then answers `enabled: true` with the
  new field `replacement_unfinished`. A former staff member in that state can
  only be reset; no enrollment token is issued to them. Adds one column (`accounts.0012`); run the
  migration as usual.
- `POST admin/orders/{id}/fulfill/` takes `to_status`, the step the caller means.
  Anything but the order's next step is a 409 that changes nothing.
- `bulk-price` and `bulk-stock` take `?dry_run=true`: the same checks, current and
  resulting values, and no store data changed (an API key's last-used time still
  moves). A repeated `dry_run` or any other query parameter there is a 400.
- Signed-in (JWT) callers can send `Idempotency-Key` on the write routes that
  accept API keys. A retry returns the first answer.
- API keys have **scopes**: a key does only what was chosen for it, and only while
  its owner's roles allow that. Keys that issue refunds need a limit per refund and
  one for 24 hours. New keys start with `cw_live_` or `cw_test_` and work only
  beside the gateway mode they were made in. `orders.read` includes each
  customer's name, email, phone and address.
- `admin/keys/` and `manage.py api_keys` create, list and revoke API keys, with a
  fresh authenticator code. A key can never manage keys.
- Audit events and admin log entries name the API key that made a change, and a
  known key being refused is recorded. Log lines never show a key.
- An API key may make 60 writes a minute, counted apart from its 120 reads.
- `GET admin/orders/` filters by `status`, `payment_status`, `fulfilment_status`,
  `created_after`, `created_before` and `q` (part of the order number). A value
  that cannot match is a 400.
- Staff onboarding and recovery: single-use recovery codes (returned by
  `mfa/confirm/`, replaced at `mfa/recovery-codes/`), "Reset MFA" in the admin,
  and `enroll_superuser_mfa --reset`. Already-enrolled staff can create recovery
  codes with a current code.
- Replacing, disabling or resetting an authenticator revokes the account's API
  keys and ends its other sign-ins; replacing does so as soon as `mfa/setup/`
  answers. Access tokens already issued work until they expire (15 minutes by
  default). Changing the password ends an unused enrollment token.

### Changed

- cAdvisor is updated to v0.62.0; the `full` monitoring profile now needs Docker
  Engine 25.0 or newer.
- Performance: `/health/` runs only the checks it publishes and each web process
  reuses the answer for about 10 seconds. The body and status codes are unchanged.

### Fixed

- The API schema now matches the answers: `Order.guest_token` and both `refresh`
  fields are optional, `Order.coupon` and `shipping_method` are nullable, and the
  400, 401, 403, 409 and 429 refusals are listed.
- A refund shows as paid only once the gateway reports it processed. One the
  gateway still calls pending stays reserved and settles by itself through the
  `refund.processed` / `refund.failed` webhooks or the five-minute sweep; if it
  fails, the amount is free again and `ALERT_RECIPIENTS` are told.
  `POST admin/orders/{id}/refund/` answers **202** for such a refund, with
  `refund.status` `pending`. Return and refund-request approvals go through
  while the refund is on its way. **Subscribe your Razorpay webhook to
  `refund.failed`.** Custom gateway adapters: `create_refund` returns a
  `RefundRecord` (INTEGRATION.md).
- Nothing ships, and no courier pickup is booked, for an order whose full amount
  is refunded or waiting at the gateway. If the gateway fails the refund, the
  order can ship.
- `reconcile_refund_attempts --refund ID --no-money-moved` also closes a pending
  refund whose id the gateway says it does not know.
- Marking a cash-on-delivery order delivered by hand now records the cash as
  collected and takes the stock, and an order whose cash is recorded can no
  longer be cancelled.
- A courier scan on a cash-on-delivery order that was not yet confirmed or
  shipped now takes those steps, so the order no longer stays pending with its
  cash collected.
- A parcel returned undelivered can no longer be marked delivered by hand.
- A refund whose gateway outcome is unknown can be finished within about 15
  minutes by resending the same request. Before, it answered 409 until a daily
  sweep. The sweep now runs every five minutes, and mails `ALERT_RECIPIENTS`
  each refund it cannot call paid or failed.
- A gateway refund notification that arrives after that sweep settles the refund
  it belongs to, instead of adding a second row and leaving the order blocked.
- A gateway conflict about the refund idempotency key is treated as an unknown
  outcome, not as a refusal that releases the money.
- A fraction of a CPU quota is no longer dropped when request slots are sized:
  1.9 CPUs counted as 1, and 0.5 as 1. Web and Celery process counts are
  unchanged. With the default six threads only the starting limit moves.
- The audit log with a malformed or impossible date, or a misspelt filter name,
  says so and lists nothing (400) instead of showing every entry.
- Django admin says when it drops an unusable filter or a saved view that is
  gone, and runs no bulk action under such a saved view.
- A refund retry asks the gateway what it already refunded before sending again,
  and sends nothing while the gateway cannot say.
- A refund whose notification arrived before the sweep now settles by itself,
  instead of blocking the order. The unknown-outcome mail covers only refunds
  still unresolved, including held-capture refunds, and survives a mail outage.
  Repeats of that mail, and of the gateway listing behind it, are spaced out.
- A retry no longer sends, or adopts a notified refund, while a refund of the
  same amount carries no attempt note. Custom gateway adapters need
  `list_refunds_for_payment` and the `refund_attempt` note to resend
  (INTEGRATION.md).
- `reconcile_refund_attempts` goes on past an attempt it cannot list, and records
  one by hand: `--refund ID` with `--done GATEWAY_REFUND_ID` or
  `--no-money-moved`. The latter closes the attempt for good; a new refund needs
  a new `Idempotency-Key`.
- A refund the gateway answers as failed is never recorded as paid.
- A refusal of a resent refund no longer releases an attempt whose earlier send
  went unanswered.
- An automatic held-capture refund stays `failed`, open to the by-hand commands,
  while the gateway's list cannot show what its attempt did. One sent with no
  answer is resent 20 minutes after that send instead of 10.
- A refund already sent is never shrunk to a smaller balance and sent again.
- A `bulk-stock` note with a null or surrogate character is a 400, in a dry run
  too.
- Cancelling a cash-on-delivery order calls the carrier only after the
  cancellation has committed, also when the call carries an `Idempotency-Key`.

### Upgrading

From 1.0.0. There is no new, renamed or removed environment variable.

1. Work through the breaking changes above.
2. Back up, as [`INSTALL.md`](INSTALL.md#upgrading) describes.
3. Source checkout: `git fetch --tags && git checkout v1.1.0`, then
   `bash scripts/release.sh`. It migrates before the new web code starts.
   Published image: `cartwright pull --tag v1.1.0`, then
   `cartwright up --tag v1.1.0 --migrate`, then
   `docker compose exec backend python manage.py backfill_totp_encryption`.
4. The five migrations add tables and columns, widen one column and add one index
   (built without blocking writes on PostgreSQL). They rewrite and delete no
   existing rows.
5. Subscribe your Razorpay webhook to `refund.processed` and `refund.failed`.
6. Let every web and worker process finish switching to 1.1.0 before you issue
   refunds.
7. For refunds by API key, create new keys (under **API keys** in the admin).
8. Enrolled staff sign in as before, and can now create recovery codes. New
   staff need an enrollment token from their user page.

With refunds pending, do not roll back to an older version: older code counts
them as paid.

## [1.0.0] - 2026-12-29

The first tagged release. It adds tax and GST documents, cash on delivery, a
reworked merchant admin, staff API keys and metrics, and makes product variants
the only source of price and stock. From here the `/api/v1` contract and the
order and payment model are stable.

### Breaking changes

- **Product variants own price and stock.** The product write API rejects
  product-level `price`, `stock`, `size`, `weight_grams`, `tax_code`, `hsn_code`
  and any unknown key with 400. `variants` is required on create, which accepts
  JSON only (form or multipart is 415): create, then PATCH the photo `image` as
  multipart. Unknown keys and tax fields on a variant are 400, and a variant
  image must belong to the product's photo pool.
- **Product reads** drop `size` and take price and stock from active variants
  only. A product with no active variant cannot be added to the cart, and one
  with no positive price is refused at checkout.
- **Product CSV export** has one row per variant, with the columns
  `product_id,product_name,product_slug,product_category,product_is_active,variant_id,variant_name,variant_sku,variant_price,variant_stock,variant_size_value,variant_size_unit,variant_weight_grams,variant_is_active,created_at`;
  `created_at` is ISO 8601 with offset, in the store time zone.
- **The unversioned `/api/...` mount is gone.** Use `/api/v1/...`. Only the
  restock-unsubscribe link already sent by email still answers on its old path.
- **Checkout requires an `Idempotency-Key` header** and refuses malformed fields
  with 400.
- **Configuration is stricter.** Outside local use the app does not start
  without a `DJANGO_SECRET_KEY` of at least 32 characters, or with an example
  value in it, `TOTP_ENCRYPTION_KEY`, a gateway or courier secret or the
  challenge secret. It also refuses `DJANGO_DEBUG=true` in production,
  `DJANGO_ENV=local` with other hosts, and the console email backend in
  production.
- **Docker Compose** publishes port 8000 on `127.0.0.1` only and defaults
  `NUM_PROXIES` to 2. Put a reverse proxy in front, and set `NUM_PROXIES` to
  the number of proxies you run.
- **New licence terms.** The free-use grant in [`LICENSE`](LICENSE) has changed;
  [`LICENSING.md`](LICENSING.md) summarises it. Read it before upgrading.

### Upgrading

Follow "Upgrading" in [`INSTALL.md`](INSTALL.md). In short:

1. Pause catalogue and variant edits, and back up.
2. Fix `.env`: replace placeholder secrets (rotate a blank or example
   `TOTP_ENCRYPTION_KEY` **before** upgrading; `INSTALL.md` has the steps) and
   check `NUM_PROXIES`.
3. Run `bash scripts/release.sh`. It migrates before the new web code starts.
4. Once no old instance is running, run `manage.py backfill_variants`. It is safe
   to repeat; run it again after rolling forward from a code rollback. A variant
   it logs as unpriced cannot be sold until you set a price.
5. Update API clients for the breaking changes above.
6. Cash on delivery is off. To offer it, read the
   [operator guide](backend/docs/deploy-runbook.md#cash-on-delivery), then set
   `COD_ENABLED=true`.

### Added

- Cash on delivery at checkout and in the reference storefront, off by default,
  with a per-order cap (`COD_MAX_ORDER_TOTAL`); stock is held until delivery,
  cancellation or refusal.
- Guest checkout in the reference storefront.
- A tax engine (GST and EU-style VAT), off until `TAX_POLICY_ENABLED` is set and
  rates are entered. See `backend/docs/tax.md`.
- GST tax invoice PDFs, created when an order ships (`issue_gst_documents`, every
  minute under Celery beat), for the order's owner, account or guest
  (`GET .../orders/<id>/invoice/`) and from the order admin. Set the address and
  GSTIN under Invoice settings, now listed under Settings in the admin.
- GST credit note PDFs, created when a refund settles, or when a cash on delivery
  parcel is refused, returned or cancelled
  (`GET .../orders/<id>/credit-note/` and the order admin).
- A reworked merchant admin with grouped navigation and a store time zone.
- A product photo gallery (up to 10 images). Variants pick a photo from it, and
  the product admin separates the product from the variants customers buy.
  Variant reads add `weight_grams` and the variant image URL. Variant tax fields
  are gone from the admin and API; the product owns tax.
- Per-user staff API keys (`Authorization: Api-Key`) for the admin and catalogue
  API, created in the admin with MFA, with `Idempotency-Key` required on every
  write made with a key. See `backend/docs/api-keys.md`.
- Prometheus metrics on an unpublished `:9808` listener (web and Celery worker),
  load alerts and Grafana panels; `/health/` gains `load` and the staff health
  detail gains `pressure`.
- `scripts/init.sh`, a one-command local start.

### Changed

- Search is shed before cart and checkout under load. The default is 6 web
  threads; `ADMISSION_SEARCH_WAIT_MS` (0 to 600, default 250) is an optional
  override. The product listing retries one shed read and keeps the previous
  results meanwhile.
- Web and Celery concurrency size themselves from PostgreSQL's connection limits,
  cores and memory; `GUNICORN_*` and `CELERY_WORKER_CONCURRENCY` are optional
  overrides.
- Catalogue search uses one indexed branch per match, and slow or cancelled
  searches have their own circuit breaker. It no longer matches typos of words
  found only in descriptions, and descriptions no longer affect result order. One
  mistyped word of a long product name still finds the product, but only when the
  search otherwise matches nothing. A substring search for a word in most product
  names is slower than before when ordered by name or price.
- A catalogue `search` term over 100 characters is a 400.
- Bulk stock adjustments write in bulk and hold row locks briefly. The admin
  "Adjust stock" action takes at most 100 products at a time.
- The product-level `price`, `stock`, `size` and `weight_grams` columns are kept,
  frozen and deprecated. A reversible, rerunnable migration gives variantless
  products a default variant and pools variant images.
- Email verification is tracked separately from account status. Accounts
  registered while the previous release is still serving, or with no recorded
  sign-up, are activated by staff.
- Repeated wrong second-factor codes lock the factor for a while.

### Fixed

- Adding a coupon in Django admin saves it; editing one no longer overwrites a
  redemption committed during the save.
- Sign-in no longer deadlocks with product deletes or SKU edits, and no longer
  fails when the cart merge has to wait (the merge finishes on a later cart
  request or sign-in). A busy cart line no longer fails or slows a captured
  payment. Each order records the cart units it took, so only those are removed.
  Cash on delivery items leave the cart when the order is placed. Celery beat
  retries pending cart cleanup.
- `migrate` waits at most 200 ms for a table lock and retries with backoff, so a
  release no longer stalls cart, checkout and catalogue behind a long query.
- A null byte in a catalogue filter or a text value is a 400, not a 500 (JSON
  fields excepted).
- Staff are alerted when an order is paid twice.

## [0.1.0] - 2026-12-13

Source-available baseline; not tagged or published. Licensed under the Business Source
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
