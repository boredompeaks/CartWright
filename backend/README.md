# Cartwright — Backend

Django 6.1 / Django REST Framework e-commerce backend (products, session cart, orders with coupons, Razorpay payments, JWT auth with email verification).

## Quick start

```bash
python -m venv venv
venv\Scripts\pip install -r requirements.txt
copy .env.example .env   # then fill in values
venv\Scripts\python manage.py migrate
venv\Scripts\python manage.py runserver
```

## Environment variables

See `.env.example`. Required in production: `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=false`, `DJANGO_ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`, `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, SMTP vars, `FRONTEND_URL`.

## Maintenance reopening

While `maintenance_mode` is on, checkout and payment verification are refused,
and a signed payment capture is recorded without being applied. After clearing
the flag, replay those recorded captures once:

```bash
python manage.py replay_maintenance_captures
```

Use `--dry-run` to list the event ids first. The command is idempotent and safe
to repeat: it applies the same handler and maintenance check as a live
delivery, and already-applied or refused rows are skipped. Automatic scheduling
of this replay is the reconciliation work in #86.

## Project layout

This repository is a **monorepo**:

```
backend/    Django project (this app)
  config/     settings, urls, wsgi/asgi
  accounts/   JWT auth, registration, email verification, password reset
  products/   Product catalog (CRUD, search, filter, pagination)
  cart/       Anonymous session-based cart
  orders/     Checkout, coupons, Razorpay payment creation/verification
  docs/       Audit, architecture, conventions, fix plan, changelog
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
| `api/orders/` | list (JWT), checkout, apply-coupon, payment, payment/verify |
| `api/settings/` | store contact channels (admin-editable via Site settings) |
| `health/` | health monitor — DB, media writability, SMTP config, Razorpay mode, pending/low-stock counts |

## Docs

- `docs/architecture.md` — system design and data flow
- `docs/conventions.md` — coding standards for contributions
- `docs/audit.md` — full technical audit with runtime verification results
- `docs/vulnerabilities.md` — flagged security findings with severity
- `docs/test-gaps.md` — missing unit/e2e coverage, flagged per endpoint
- `docs/fix-plan.md` — phase-by-phase remediation plan
- `docs/changes.md` — running changelog
