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

## How to plug in

1. **Payment provider.** Implement the `ProviderAdapter` protocol in
   `backend/orders/provider.py` (signature verify, fetch record, create intent,
   create refund, verify webhook) and point `PAYMENT_PROVIDER_ADAPTER` at your
   class. The boot check refuses a non-conforming adapter.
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
  existing conventions: DRF class-based views, capability checks in
  `common/permissions.py`, Decimal money, `transaction.atomic()` +
  `select_for_update()` on side-effectful flows.
- Add capabilities to `common/roles.py` rather than inlining `is_staff` checks.
- Every schema change needs a migration and a `makemigrations --check` clean run.
- Tests run on PostgreSQL; SQLite is a development fallback only.
- Documentation gates: `scripts/doc_claims.py` and `scripts/changelog_figures.py`.

## Packaging and compatibility

- Container: `ghcr.io/<owner>/<repo>-backend:vX.Y.Z` (see `RELEASING.md`).
- CLI: `pip install cartwright-cli` (the PyPI name `cartwright` is already taken).
- No SDK is published. The REST contract is the interface; generate a client from
  the committed `backend/docs/openapi.yaml` (or the live staff-only
  `/api/v1/schema/`) if you need one rather than depending on a hand-written
  wrapper. Regenerate the file after any API change -- the CI drift gate
  fails when it no longer matches the code.
- Pre-1.0, minor versions may break; read `CHANGELOG.md` before upgrading.
