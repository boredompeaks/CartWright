# Integrating with Cartwright

Cartwright is a headless commerce core you build on top of, not a storefront
you fork. This is the map: what it does, where the contracts are, how to plug
in, and how to extend.

## Feature map

| Area | What the core provides |
|---|---|
| Catalog | products, variants, pricing, media, stock movements, restock alerts |
| Cart | anonymous session cart, item quantities, availability checks |
| Checkout | server-side pricing, coupons, shipping selection, stock reservations |
| Orders | order + item snapshots, explicit state machine, status events |
| Payments | provider seam, intent creation, verify, webhook reconciliation, held captures |
| Inventory | reservations, available-to-sell, single sale-commit writer |
| Shipping | methods, rates, shipments, tracking events, provider records |
| Returns | return requests, eligibility windows, refund requests |
| Refunds | reservations, idempotency keys, failure taxonomy, sweep |
| Accounts | JWT auth, email verification, password reset, addresses, TOTP |
| Admin | TOTP-protected Django admin, capability-based staff API |
| Ops | health probes, dashboard, audit log, reconciliation commands |
| Async | Celery worker + beat, notification outbox |

## API contracts

- The endpoint-by-endpoint contract is [`backend/docs/api-contract.md`](backend/docs/api-contract.md).
- The machine-readable v1 schema is the committed
  [`backend/docs/openapi.yaml`](backend/docs/openapi.yaml), generated from the
  code with `drf-spectacular`. The same schema is served live, staff-only, at
  `/api/v1/schema/` with Swagger UI at `/api/v1/schema/swagger-ui/` and Redoc
  at `/api/v1/schema/redoc/`. CI regenerates it and diffs it against the
  committed file, so the file cannot silently go stale; regenerate it from
  `backend/` with `python manage.py spectacular --color --validate --file docs/openapi.yaml`.
  Permission, transaction and idempotency semantics are not in the schema --
  `api-contract.md` above remains authoritative for those.
- The design rationale is [`backend/docs/architecture.md`](backend/docs/architecture.md).
- The API surface is `/api/v1/{store,account,admin,webhooks}/...`; the legacy
  `/api/...` mount is removed. The only `/api/...` spellings left are the
  already-emailed `/api/products/restock-unsubscribe/` alias and the refresh
  cookie's `Path=/api/` (kept because an already-issued cookie would shadow a
  narrower one and log users out).
- Auth: JWT for customer/order endpoints, Django session for the anonymous cart
  (checkout needs both cookies and the Bearer token), capability checks for
  staff. The admin UI additionally requires TOTP.
- Money: `Decimal` server-side, integer minor units at the gateway, amounts
  never accepted from the client.

## Endpoint map

| Namespace | Domain |
|---|---|
| `/api/v1/store/` | catalog, cart, checkout, orders, shipping, returns |
| `/api/v1/account/` | registration, login, token refresh, verification, password reset, addresses |
| `/api/v1/admin/` | dashboard, orders, catalog, customers, audit, health, settings |
| `/api/v1/webhooks/` | provider delivery endpoints (signature-authenticated) |
| `/health/` | public probe (DB, media, shipping config) |

## Using the API without a storefront

For an install reached at `http://localhost:8000`. Elsewhere, use your HTTPS
address and also send it as the `Referer` header on guest writes.

### Payments, before taking real orders

Required. Set `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` and
`RAZORPAY_WEBHOOK_SECRET` in `.env`, then run `docker compose up -d`. In the
Razorpay dashboard add the webhook `https://<your-host>/api/v1/webhooks/razorpay/`
with the same secret and the events `payment.authorized`, `payment.captured`,
`payment.failed`, `refund.processed` and `refund.failed`. Without the secret every delivery is
answered 503, and a payment whose browser never returns is not recorded.

### Staff second factor

Every staff role that handles money, stock or customer data signs in with a
password and a code from an authenticator app. Other active staff may turn this
on: issue them a token and they follow steps 3 and 4 below. From then on every
sign-in asks them for the code, until they turn it off or are reset. Customers
cannot enroll.

**First install, in order:**

1. The owner is a superuser, enrolled on the server with
   `enroll_superuser_mfa` (see [INSTALL.md](INSTALL.md#install-the-core)).
2. In the admin, the owner adds a user, ticks "Staff status", saves, and gives
   them a staff role (below).
3. On that user's page, "Multi-factor authentication", "Issue enrollment token".
   It is emailed and shown once. It works once, for 24 hours; a new one ends the
   old one.
4. The staff member opens `MFA_ENROLL_URL` (the storefront's
   `/staff/mfa/enroll`) and enters username, password and token. Without a
   storefront:

```bash
API=http://localhost:8000/api/v1
CREDS='"username":"<username>","password":"<password>","enrollment_token":"<token>"'
curl -s -X POST $API/account/mfa/setup/ -H 'Content-Type: application/json' -d "{$CREDS}"
# add "secret" from the reply to an authenticator app, then send its current code
curl -s -X POST $API/account/mfa/confirm/ -H 'Content-Type: application/json' -d "{$CREDS,\"code\":\"<code>\"}"
# wait for the next code; superusers start here
curl -s -X POST $API/account/login/ -H 'Content-Type: application/json' -d '{"username":"<username>","password":"<password>","totp":"<code>"}'
```

The last reply carries `access`, the Bearer token for staff calls. Each code
works once.

`confirm` returns eight `recovery_codes`, shown only then. Keep them: each one
works once in `totp` at sign-in. After 5 wrong codes in a row, every code is
refused for 15 minutes.

**Lost phone, with a recovery code.** Sign in with one code, then enroll the new
phone with another:

```bash
curl -s -X POST $API/account/login/ -c jar -H 'Content-Type: application/json' -d '{"username":"<username>","password":"<password>","totp":"<recovery code 1>"}'
AUTH="Authorization: Bearer <access from that reply>"
curl -s -X POST $API/account/mfa/setup/ -b jar -c jar -H "$AUTH" -H 'Content-Type: application/json' -d '{"code":"<recovery code 2>"}'
# add the new "secret" to the app, then send its current code
curl -s -X POST $API/account/mfa/confirm/ -b jar -c jar -H "$AUTH" -H 'Content-Type: application/json' -d '{"code":"<code>"}'
```

`setup` turns the old device off and revokes your API keys at once. Nobody can
sign in to the account until `confirm` (or an administrator's reset). Your other
sessions can no longer refresh, but access tokens already issued work until they
expire (15 minutes by default). `confirm` returns eight new codes. Keeping the
cookie jar keeps this one signed in. `setup` issues a new secret each time: to
get one again before confirming, call `token/refresh/` with the jar, then `setup`
with the new Bearer token and no `code`.

**Turning it off** (`account/mfa/disable/` with a code from the app) ends your
API keys. A role that requires the factor must enroll again before its next
sign-in; anyone else signs in with a password, and needs a new token to turn it
back on.

**New recovery codes** need a code from the app, not a recovery code:

```bash
curl -s -X POST $API/account/mfa/recovery-codes/ -H "$AUTH" -H 'Content-Type: application/json' -d '{"code":"<code>"}'
```

**Lost phone, no recovery code:**

- Staff: an administrator opens your user page and chooses "Reset MFA". This
  ends your sign-ins, revokes your API keys and issues a new enrollment token. An
  administrator cannot reset themselves, a superuser, or anyone with rights they
  lack, and a `superadmin` role cannot issue tokens for roles it cannot grant.
  Access tokens already issued work until they expire (15 minutes by default).
- Superuser: `manage.py enroll_superuser_mfa <username> --reset`.

A changed password, a deactivation or removing "Staff status" ends an unused
enrollment token; issue a new one.

### Staff roles and variant stock

Staff API calls need a staff role, superuser or not. In the admin open Users,
the account, "Staff roles", add the role (for stock, `inventory`), save and confirm; you
can grant it to yourself. Then, for a product with two or more variants:

```bash
curl -s -X POST $API/admin/inventory/adjustments/ -H "Authorization: Bearer <access>" \
  -H 'Content-Type: application/json' \
  -d '{"product_id":1,"variant_id":1,"delta":10,"reason":"restock"}'
```

### A guest order

The cart belongs to the cookies, writes repeat the `csrftoken` cookie in
`X-CSRFToken`, and later calls on the order send its `guest_token` in
`X-Guest-Order-Token`.

```bash
curl -s -c jar -b jar $API/store/cart/        # sets the cookies
CSRF=$(awk '$6=="csrftoken"{print $7}' jar)
curl -s -c jar -b jar -X POST $API/store/cart/ -H "X-CSRFToken: $CSRF" \
  -H 'Content-Type: application/json' -d '{"product_id":1,"quantity":1}'
curl -s -c jar -b jar -X POST $API/store/orders/checkout/ -H "X-CSRFToken: $CSRF" \
  -H "Idempotency-Key: $(openssl rand -hex 16)" -H 'Content-Type: application/json' \
  -d '{"guest_email":"buyer@example.com","full_name":"A Buyer","phone":"9876543210","address":"1 Road","city":"Pune","state":"Maharashtra","pincode":"411001"}'
# the reply carries the order "id" and "guest_token"
curl -s -c jar -b jar -X POST $API/store/orders/payment/ -H "X-CSRFToken: $CSRF" \
  -H "X-Guest-Order-Token: <guest_token>" -H "Idempotency-Key: $(openssl rand -hex 16)" \
  -H 'Content-Type: application/json' -d '{"order_id":<id>}'
```

## How to plug in

1. **Payment provider.** Implement the `ProviderAdapter` protocol in
   `backend/orders/provider.py` (signature verify, fetch record, create intent,
   create refund, fetch refund, verify webhook) and point
   `PAYMENT_PROVIDER_ADAPTER` at your class. The boot check refuses a
   non-conforming adapter.
   To resend a refund whose response was lost, also provide
   `list_refunds_for_payment` (the complete list, or raise) and have
   `create_refund` store its idempotency key on the refund as the note
   `refund_attempt`, returned in `raw["notes"]`. Without the listing every such
   retry answers 502, and so does one while a listed refund of the same amount
   has no note. An operator then
   [records it by hand](backend/docs/held-payments.md#recording-a-refund-by-hand).
   A refund the gateway refused outright (`ProviderRefundRefused`) moved no
   money, so a retry sends it again without a listing, unless an earlier send of
   that refund went unanswered.
   `create_refund` returns a `RefundRecord` (`refund_record_from_raw`). Only the
   status `processed` shows a customer as refunded and `failed` frees the
   amount. Any other status, none, or a bare id string keeps the refund pending
   while the store asks `fetch_refund` every five minutes, so `fetch_refund`
   must return the status or the refund never settles.
2. **Lifecycle hooks.** From your own `AppConfig.ready()`, call
   `orders.lifecycle.register_lifecycle_hook(event, hook)`. Hooks run after
   commit, never veto, and must be idempotent and outbox-backed.
3. **Shipping provider.** Register a `ShippingProvider` row and implement the
   provider-side tracking/label integration behind it.
4. **Notifications.** Enqueue through `common.notifications`; the outbox and the
   Celery drain deliver, so no request thread sends email.
5. **Storefront.** Treat the API as the product boundary: any frontend (Next.js,
   mobile, another vendor's) can consume it. The bundled storefront is an example,
   not a requirement.

## How to extend

- Add a Django app under `backend/`, register it in `INSTALLED_APPS`, and keep the
  existing conventions: DRF views (one endpoint per view), capability checks in
  `common/permissions.py`, Decimal money, `transaction.atomic()` +
  `select_for_update()` on side-effectful flows.
- Add capabilities to `common/roles.py` rather than inlining `is_staff` checks.
- Every schema change needs a migration and a `makemigrations --check` clean run.
- Tests run on PostgreSQL; SQLite is a development fallback only.
- Documentation gates: `scripts/doc_claims.py` and `scripts/changelog_figures.py`.

## Packaging and compatibility

- Container: `ghcr.io/<owner>/<repo>-backend:vX.Y.Z` (see `RELEASING.md`).
- CLI: `pip install ./cli` from a source checkout (not on PyPI yet).
- No SDK is published. The REST contract is the interface; generate a client from
  the committed `backend/docs/openapi.yaml` (or the live staff-only
  `/api/v1/schema/`) if you need one rather than depending on a hand-written
  wrapper. Regenerate the file after any API change -- the CI drift gate
  fails when it no longer matches the code.
- Pre-1.0, minor versions may break; read `CHANGELOG.md` before upgrading.
