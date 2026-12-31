# Changelog

All notable changes to Cartwright are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). The per-task engineering ledger is
`backend/docs/changes.md`; `RELEASING.md` describes the release process.

## [Unreleased]

### Breaking

**Breaking for API clients: codes and money.** `error` texts, `details` and HTTP
statuses are unchanged. The table of codes is in `backend/docs/api-contract.md`.

- Missing `Idempotency-Key`: `validation_error` is now `idempotency_key_required`.
- Key reused for another request: `conflict` is now `idempotency_key_reused`.
- Payment still being created: `conflict` is now `request_in_progress`.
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
- Refund refused by the gateway: `conflict` is now `refund_failed`.
- Refund outcome unknown (502): `server_error` is now `refund_unclear`.
- Earlier refund or refund request still open: `conflict` is now `refund_pending`.
- More than the refundable balance: `conflict` is now `refund_over_balance`.
- Refund attempt closed: `conflict` is now `refund_attempt_closed`.
- API key over its refund limit: `validation_error` or `conflict` is now `api_key_limit`.
- Refund amounts (`amount`, `refunded_total`, `refundable_remaining`): a number such
  as `250.0` is now a string, `"250.00"`. Requests accept both.
- `amount_in_rupees`: a number such as `1049.0` is now a string, `"1049.00"`.
- Schema: `TokenRefresh` is now `TokenRefreshRequest` and `TokenRefreshResponse`.
- Schema: `Order.coupon` and `Order.shipping_method` were non-null, now nullable.
- Schema: `Order.guest_token` and both `refresh` fields were required, now optional.

**Other breaking changes**

- **API keys made in 1.0.0 can no longer issue refunds or delete products.** Their
  other uses keep working until they expire. For refunds, create a key with the
  `refunds.create` scope and its limits, and send `amount`.
- **API keys must send `amount` to refund.** Without it the call is a 400.
- **API keys must send `to_status` to fulfil an order.** Without it the call is a
  400.
- A refund `Idempotency-Key` resent with another amount or reason is refused
  (409) for every caller, whether the attempt settled, failed or is unresolved.
  Before, a settled refund was returned as if it matched. An unresolved attempt
  the provider had already paid is recorded even when the answer is 409.
- `Idempotency-Key`, on refunds and the other write routes that accept API keys,
  is 1 to 128 letters, digits and `. _ : -`, as at checkout. A keyed request
  whose body is not a JSON object is a 400.
- The other write routes that accept API keys refuse `dry_run`, in the query or
  the body (400), instead of ignoring it and writing. Those routes now read every
  request body, so one that cannot be parsed is a 400 or 415.
- **`GET admin/orders/` no longer ignores query names.** A parameter that used to
  be ignored may now filter the list, and an unknown one is a 400.
- **Staff enrollment needs a token.** `mfa/setup/` and `mfa/confirm/` without a
  signed-in session take `enrollment_token` beside the username and password. An
  admin issues it from the staff user page. Enrolled accounts need no change.
  Run the migration as usual.
- **Trusted browsers are asked for a code again.** "Trust this device" from
  1.0.0 no longer applies, and it now ends when the authenticator changes.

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

- With refunds pending, do not roll back to an older version: older code counts
  them as paid.
- During a deploy, let every web and worker process finish switching to the new
  version before you issue refunds.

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
