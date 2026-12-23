# Cartwright — Backend

Django 6.1 / Django REST Framework commerce API: catalog and variants,
session cart, orders with coupons, payment-provider seam (Razorpay adapter by
default), inventory reservations, shipping, returns, refunds, audit, and JWT
auth with email verification.

## Quick start

```bash
python -m venv venv
venv\Scripts\pip install -r requirements.txt
copy .env.example .env   # then fill in values
venv\Scripts\python manage.py migrate
venv\Scripts\python manage.py runserver
```

## Environment variables

See `.env.example` (essentials) and `.env.reference` (optional keys). Required in production: `DJANGO_SECRET_KEY`,
`DJANGO_DEBUG=false`, `DJANGO_ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`, SMTP
vars, `FRONTEND_URL`, and the payment keys for the configured adapter
(`RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET` for the
default `orders.provider.RazorpayAdapter`). `PAYMENT_PROVIDER_ADAPTER` selects
the adapter; it is boot-checked before the server starts.

## Project layout

This repository is a **monorepo**:

```
backend/    Django project (this app)
  config/     settings, urls, wsgi/asgi, celery, MFA admin
  accounts/   JWT auth, registration, email verification, password reset,
              TOTP devices, addresses
  products/   catalog, variants, stock movements, reservations, restock alerts
  cart/       Anonymous session-based cart
  orders/     checkout, coupons, payment provider seam, webhooks, order state
              machine, inventory commit, refunds, returns, guest claims
  shipping/   methods, rates, shipments, shipping providers
  common/     audit events, notification outbox, money helpers
  ops/        health, dashboard, reconciliation commands
  docs/       architecture, conventions, audit, runbooks, changelog
  requirements.txt
frontend/   Next.js 16 storefront (see frontend/PLAN.md)
BACKEND_REQUESTS.md   cross-repo backend gaps logged by the frontend team
```

## API map

| Prefix | Endpoints |
|---|---|
| `api/accounts/` | register, login (JWT), token/refresh, verify-email, resend-verification, username-available, forgot-username, password-reset, password-reset/confirm |
| `api/products/` | list (search/category/price/ordering/pagination), detail by slug |
| `api/cart/` | get/add items (session), item patch/delete |
| `api/orders/` | list (JWT), checkout, apply-coupon, payment, payment/verify, returns |
| `api/shipping/` | shipping methods/rates, shipment tracking |
| `api/settings/` | store contact channels (admin-editable via Site settings) |
| `health/` | public health probe — DB, media writability and shipping configuration; business counters and provider modes live on the staff-only `api/v1/admin/health/` |

The current namespaced surface is `api/v1/{store,account,admin,webhooks}/`;
the `api/...` paths above remain as legacy aliases until the frontend cutover.

## Docs

- `docs/openapi.yaml` — committed OpenAPI schema for `/api/v1/` (regenerate with `python manage.py spectacular --color --validate --file docs/openapi.yaml`; the same schema is served staff-only at `/api/v1/schema/`)
- `docs/api-contract.md` — write-endpoint permission/idempotency semantics (not in the schema)
- `docs/architecture.md` — system design and data flow
- `docs/conventions.md` — coding standards for contributions
- `docs/audit.md` — full technical audit with runtime verification results
- `docs/vulnerabilities.md` — flagged security findings with severity
- `docs/test-gaps.md` — missing unit/e2e coverage, flagged per endpoint
- `docs/fix-plan.md` — phase-by-phase remediation plan
- `docs/changes.md` — running changelog
