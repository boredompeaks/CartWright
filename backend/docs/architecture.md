# Architecture

## Overview

Cartwright is a headless commerce core: an API-only Django 6.1 / DRF service
(no server-rendered pages beyond `/admin/`) plus a separate Next.js reference storefront.
The backend is the source of truth for catalog, cart, pricing, orders,
payments, inventory, shipping, returns and audit.

```
config/      settings, root URL router, WSGI/ASGI, Celery app, MFA admin site
accounts/    identity: registration, JWT login, email verification, password
             reset, TOTP devices, saved addresses
products/    catalog: Product, ProductVariant, StockMovement,
             StockReservation, RestockNotification
cart/        Cart + CartItem keyed by the Django session (anonymous users)
orders/      Order, OrderItem, Coupon, OrderStatusEvent, PaymentEvent,
             Refund, RefundRequest, ReturnRequest, GuestClaimCode; checkout,
             payment-provider seam, webhooks, state machine, inventory commit
shipping/    ShippingMethod, ShippingRate, Shipment, ShipmentEvent,
             ShippingProvider
common/      AuditEvent, NotificationOutbox, SavedFilter, money helpers
ops/         health, dashboard, audit views, reconciliation commands
```

## Authentication and authorization

| Surface | Mechanism |
|---|---|
| Order list, returns, refund requests | JWT (`rest_framework_simplejwt`), `IsAuthenticated` (the default permission) |
| Checkout, payment | guests allowed (`AllowAny`); a guest order is then addressed with its guest token |
| Cart | Django session cookie; anonymous sessions are supported |
| Catalog reads | public; writes are capability-checked for staff |
| Account flows | public, deliberately enumeration-safe |
| Admin UI | Django admin behind TOTP MFA (`config.admin.MFAAdminConfig`) |
| Staff API | capability checks in `common/permissions.py`, not inline `is_staff` |

The cart lives in the Django session. Checkout needs the session cookie to find
it; a signed-in client also sends its Bearer token so the order attaches to the
account. Guest orders are claimed later through a
guest-claim code (`GuestClaimCode`), not by merging the cart on login.

## Purchase path

```
1. POST /api/v1/store/cart/     session cart, availability checked
2. POST /api/v1/store/orders/checkout/   server-side pricing + coupon validation;
                               Order + OrderItems snapshot (status=pending);
                               StockReservation minted under product locks
3. POST /api/v1/store/orders/payment/    provider intent created through the configured
                               adapter (default orders.provider.RazorpayAdapter);
                               idempotent per order
4. Client pays via the provider's checkout
5. POST /api/v1/store/orders/payment/verify/
      signature verified, then the payment is re-read from the provider and
      bound (exact minor units, captured-only) before any sale commits
      transaction.atomic + select_for_update
      idempotency gates on order state and the gateway payment id
      stock decremented, coupon used_count++, status -> confirmed,
      paid items removed from the session cart
```

The provider transport lives behind `ProviderAdapter`
(`orders/provider.py`); the binding rules stay in the core so an adapter
cannot smuggle a float amount or an uncaptured status through. The adapter is
selected by `PAYMENT_PROVIDER_ADAPTER` and validated at boot by
`orders.checks`.

## Money

- `Decimal` everywhere; `OrderItem.price` snapshots the product price at
  checkout.
- Discounts: percentage (optional cap) or fixed, clamped to the subtotal.
- `Order.total_amount` is computed server-side; clients never send amounts.
- Gateway amounts are integer minor units via `common.money.to_minor_units`.
  The money columns are 2-dp, so `DEFAULT_CURRENCY` must be a two-decimal
  ISO 4217 currency.

## Inventory

- `StockReservation` is minted at checkout, converted on confirmation,
  released on a failed verify or cancel, and expired by the TTL reconciler.
- Checkout locks product rows in ascending id order and enforces the
  available-to-sell figure (on-hand minus safety stock minus unexpired
  holds), so an oversell is refused with 409 before a payment intent exists.
- `orders.inventory.commit_order_sale` is the single sale writer, shared by
  the verify view and the webhook. Its locked re-check is the late-capture
  backstop.

## Order lifecycle and webhooks

- `orders/state.py` owns the transition machine; every transition appends one
  immutable `OrderStatusEvent` in the same transaction.
- The webhook endpoint `POST /api/v1/webhooks/razorpay/` authenticates the
  provider by HMAC over the raw body, records every signed delivery in
  `PaymentEvent` (unique `event_id` is the replay defence), and reconciles
  captures idempotently. An unconfigured webhook secret fails closed (503).
  A capture that arrives before its order is bound stays `recorded`, asks for
  redelivery (503) for 15 minutes; once bound only the strand healer applies it,
  after reading the payment at the gateway (the drain never does).
- A capture can be *held* (maintenance mode or a late capture): it is recorded
  without being applied, and the scheduled `drain_recorded_captures` command
  replays it through the same idempotent handler. The manual equivalent is
  `python manage.py replay_maintenance_captures`.
- `orders/lifecycle.py` exposes after-commit hooks (no veto); a failing hook is
  logged and can never roll back money that already moved.

## Returns and refunds

`Refund`, `RefundRequest` and `ReturnRequest` cover the post-purchase flows.
The admin refund seam is the only writer of `Refund`; webhook refund events
are recorded, never re-issued.

## Async and notifications

`NotificationOutbox` rows are written inside the business transaction;
Celery workers/beat drain them, so no email is sent on the request thread.
`common.notifications.enqueue` never raises. Celery also runs reservation
expiry, capture drains and other scheduled sweeps.

## Settings and database

- Env-driven via python-dotenv (`config/settings.py`).
- PostgreSQL is the authoritative engine. SQLite is a development fallback
  only; outside development an invalid or missing database URL fails closed.
- `SECRET_KEY` boot-guarded: startup fails if `DJANGO_DEBUG=false` and no key.
- CORS allow-list with `CORS_ALLOW_CREDENTIALS=True` (needed for the session
  cart).
- Email via a configurable SMTP backend; verification/reset links point at
  `FRONTEND_URL`.

## URL families

`/api/v1/{store,account,admin,webhooks}/`. The one legacy path left is
`/api/products/restock-unsubscribe/`, carried by already-sent emails.

## Known constraints

1. No cart ownership: carts are unguessable only by session-id entropy
   (`Cart` has no user FK).
2. Media is served by an explicit `django.views.static.serve` route against
   `MEDIA_ROOT`, deliberately last in the urlconf so an application route can
   never be shadowed.
3. Some deployment identifiers (container names, network, backup filenames,
   database users) still use the historical project name until the code and
   infrastructure rename lands; documentation uses Cartwright for the product.
