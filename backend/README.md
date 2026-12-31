# Cartwright — Backend

Django 6.1 / Django REST Framework commerce API: catalog and variants,
session cart, orders with coupons, payment-provider seam (Razorpay adapter by
default), inventory reservations, shipping, returns, refunds, audit, and JWT
auth with email verification.

## Quick start

To run the core, see [`../INSTALL.md`](../INSTALL.md). To work on it, see
[`../CONTRIBUTING.md`](../CONTRIBUTING.md) ("Setup").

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
  tax/        tax engine and rate tables
  docs/       architecture, conventions, runbooks, changelog
frontend/   Next.js 16 reference storefront, not part of the core
```

## API map

| Prefix | Endpoints |
|---|---|
| `api/v1/store/` | products, cart, orders and payment, shipping, config |
| `api/v1/account/` | registration, login, tokens, verification, password reset, MFA, account export and erasure |
| `api/v1/admin/` | dashboard, orders, inventory, bulk price and stock, audit log, health |
| `api/v1/webhooks/` | `razorpay/` |
| `health/` | public probe |

The full list is [`docs/openapi.yaml`](docs/openapi.yaml).

Index: [`docs/README.md`](docs/README.md).
