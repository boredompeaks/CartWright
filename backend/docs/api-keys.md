# Staff API keys

A key lets a script, integration or plugin call the REST API as one staff member.

## Staff

Create and revoke keys under **API keys** in the admin (`/admin/api-keys/`).

- You choose what a key may do (its **scopes**), from what your own roles allow.
  Nothing is chosen for you.
- A key can do what its scopes **and** your roles allow **at the moment of each
  request**. A role change, deactivation or losing staff status applies to the
  next request; one already running finishes.
- A key that issues refunds needs two limits, in the store's currency: the most
  it may refund at once and in any 24 hours. Refunds in progress count, and so do
  failed ones whose outcome at the gateway is still unknown. Refunds you issue
  yourself do not.
- A key belongs to the payment gateway mode it was made in. A `cw_test_` key
  stops working when the store switches to live gateway keys, and a `cw_live_`
  key never works beside test ones.
- Creating a key needs multi-factor authentication on your account and a fresh
  code. If your role does not require it, you can still turn it on: ask an
  administrator for an enrollment token, then follow
  [the enrollment steps](../../INTEGRATION.md#staff-second-factor). You are then asked for a code at every
  sign-in.
- The key is shown once. Only a hash and the first 16 characters are kept.
- It expires after 90 days unless you choose otherwise (at most 365).
- Changing, resetting or disabling your password revokes all your keys, and so
  does disabling, resetting or re-enrolling MFA, or being deactivated or losing staff
  status. Revoked keys never come back: create new ones. (A direct database or
  bulk `update()` change sends no event: the key is refused while the account is
  ineligible, but is not revoked.)
- Superuser accounts cannot have keys.
- `staff.manage` holders can list and revoke other people's keys, never read or
  create them.
- Keys made in 1.0.0 (`cwk_...`) keep working until they expire, without refunds
  or product deletion. Create a new key for refunds.

The same can be done over the API, signed in as a person (never with a key):

| Route under `/api/v1` | |
|---|---|
| `GET admin/keys/` | list |
| `POST admin/keys/` | create: `name`, `scopes`, `code`, and optionally `days`, `refund_limit`, `refund_daily_limit` |
| `POST admin/keys/{id}/revoke/` | revoke |

Or from a shell on the server: `manage.py api_keys create`, `list` and `revoke`.
`create` asks for the person's authenticator code too.

## Integrators

```
Authorization: ApiKey cw_live_...
```

`Api-Key` works too.

Keys work only on these routes under `/api/v1`. Everywhere else, including
`account/` and the admin, a request that carries a key is refused with `401`.

| Route | Methods | Scope |
|---|---|---|
| `store/products/`, `store/products/{slug}/` | GET | any key; staff-only details need `products.write` |
| `store/products/`, `store/products/{slug}/` | POST, PUT, PATCH | `products.write` |
| `admin/products/bulk-price/` | POST | `products.write` |
| `admin/products/bulk-stock/` | POST | `inventory.adjust` |
| `admin/inventory/adjustments/`, `store/products/inventory/adjustments/` | POST | `inventory.adjust` |
| `admin/orders/`, `admin/orders/{id}/` | GET | `orders.read` |
| `admin/orders/{id}/fulfill/` | POST | `orders.fulfill` |
| `admin/orders/{id}/cancel/` | POST | `orders.cancel` |
| `admin/orders/{id}/refund/` | POST | `refunds.create` |
| `admin/health/` | GET | `reports.read` |

A key without the scope gets a `403` that names it. No key can delete a product,
and no scope exists for customers, staff, settings or platform configuration.
`orders.read` still returns personal data: each order carries the customer's name,
phone and address, and a guest's email. Give it only to a tool that may hold that.
Changing a variant's stock through a product edit needs `inventory.adjust` too.
`orders.fulfill` can record money: fulfilling a cash-on-delivery order to
`delivered` records its cash as collected.

### Finding orders

`GET admin/orders/` takes these filters, for a key and for a signed-in person.
All those given must match.

| Filter | Value |
|---|---|
| `status`, `payment_status`, `fulfilment_status` | one value each, as in `openapi.yaml` |
| `created_after`, `created_before` | ISO 8601 time: from the first, up to but not including the second |
| `q` | part of the order number, in any letter case |

A value that does not exist, a blank one or a repeated filter is a `400`, never an
empty or unfiltered list. So is any query name other than these filters, `page`,
`page_size` and `format`. Give times an offset, such as `2026-12-01T00:00:00Z`;
without one they are read in the server's time zone. In a URL, write the `+` of an
offset as `%2B`.

When acting on a filtered list changes it (fulfilling every `unfulfilled` order,
say), the rows move up: read page 1 again instead of going on to page 2.

### Example: a refund bot

On the server, create a key for a finance or admin user who has MFA set up. The
command asks for their authenticator code and prints only the key on stdout:

```sh
KEY=$(python manage.py api_keys create asha "refund bot" \
  --scope orders.read --scope refunds.create \
  --refund-limit 500 --refund-daily-limit 2000)
```

Scopes and limits are fixed for the life of the key. Then refund part of order
1042, naming the action so a retry cannot pay twice:

```sh
ACTION_ID=$(uuidgen)  # one per refund; a retry sends the same value
curl -X POST https://store.example/api/v1/admin/orders/1042/refund/ \
  -H "Authorization: ApiKey $KEY" \
  -H "Idempotency-Key: $ACTION_ID" \
  -H "Content-Type: application/json" \
  -d '{"amount": "250.00", "reason": "Item arrived damaged"}'
```

`201` means refunded; `200` means this `Idempotency-Key` had already refunded it.
On a timeout, a `502` or a `429`, send the same request again with the same value.

After a timeout or a `502` the outcome is not known yet, and the resend can answer
`409` "already in progress" for up to about 15 minutes. That is expected: keep
resending the same request a few minutes apart, and the store then finishes it
without paying twice: it asks the gateway what it already refunded before sending
again, and answers `502` while the gateway cannot say. Do not use a new value, which asks for a new refund. Until
it is resolved, other refunds on that order can be refused too.

A refusal carries `error` saying which of these it is:

| Status | `error` says | What to do |
|---|---|---|
| 400 | `Idempotency-Key` or reason missing, `Name the amount` | Add it and resend |
| 400 | above the limit per refund, or another currency | A signed-in person issues it |
| 401 | `Invalid API key.` | The owner looks up the key under **API keys** or `manage.py api_keys list`, which say why it is refused, then creates a new one |
| 403 | lacks the `refunds.create` scope | Create a new key with it |
| 403 | your role does not allow `refunds.create` | A staff administrator gives the owner a role that does |
| 409 | already in progress | Resend the same request later |
| 409 | gateway outcome is unknown | Retry in 15 minutes. Otherwise resend the earlier refund's request with its own value. If that cannot settle it, someone with server access runs `manage.py reconcile_refund_attempts` ([held payments](held-payments.md)) |
| 409 | above what is left for 24 hours | Retry later, or a signed-in person issues it |
| 409 | no refund limits, or the key was revoked | Create a new key |
| 409 | different amount or reason | Resend the original with the same value. A new value is only for a different refund, after reading the order to check the first did not happen |
| 409 | this refund attempt was closed | If the money is still owed, use a new value |
| 409 | anything else about the order or an earlier attempt | Read the order first; do not resend blindly |

### Keys made in 1.0.0

A `cwk_` key keeps reading and writing until it expires, in either gateway mode.
Its owner has to:

- create a new key to refund (no 1.0.0 key can), and send `amount`;
- delete products signed in: no key can;
- send `to_status` to fulfil;
- send an `Idempotency-Key` in the format below, and no `dry_run` except on the
  two bulk routes;
- stay within 60 writes a minute.

### Retrying safely

Every write made with a key (product create and update, stock
adjustment, bulk stock and price, fulfil, cancel, refund) requires an
`Idempotency-Key` header, one value per intended action: at most 128 characters
from `A-Z a-z 0-9 . _ : -` (a UUID works). Signed-in (JWT) callers may send it
on the same routes and get the same protection; checkout takes the same format.
A keyed request body must be a JSON object (or a form upload).

- Retry with the same value and body: the first answer comes back and nothing
  happens twice. Uploaded files are compared by content.
- Same value, different request: `409`.
- A refused request (4xx) is not remembered, so it can be corrected and resent.
  Refunds differ, see below.
- Values are per staff member, so they survive rotating the key.
- Values are remembered for 30 days; a daily purge
  (`purge_notification_outbox`) then removes them and a reused value runs as a
  new request.

Answers are those of the original call; read the resource again for its current
state.

Refunds keep their own rule, for every caller: once a refund attempt exists
under a value, the value belongs to it for as long as the refund exists, even if
the attempt failed or its outcome is unknown.

- Resend the same amount and reason to retry or re-read it. A settled refund
  answers `200` "Refund already issued" with current totals.
- Another amount or reason is a `409`. Use a new value only for a different
  refund, after reading the order to check the first did not happen.
- Leaving `amount` out means the amount the value already has, not the remaining
  balance.
- If a retry finds that the provider had already paid, the refund is recorded
  first, so a `409` can still leave it settled: read the order.

A key must send `amount`: leaving it out, which refunds the whole balance for a
person, is a `400`. Above the key's limit per refund is a `400`; above what is
left of its 24 hours is a `409`. Neither reaches the gateway.

Fulfil takes `{"to_status": "shipped"}`, the step you mean, and requires it from
a key. Anything but the order's next step is a `409` that changes nothing, so a
retry under a new value cannot ship and then deliver.

### Trying a bulk write first

`bulk-price` and `bulk-stock` accept `?dry_run=true`: the same checks and
permissions, and `preview` with each item's current and resulting value. No store
data changes and nothing is audited; only the key's "last used" time may move. It
needs no `Idempotency-Key`. Prices and stock can still change before the real
call.

So that a preview can never turn into a write:

- on those two routes, send `dry_run` once, as `true` or `false`, and no other
  query parameter;
- every other write route a key can reach refuses `dry_run` (in any spelling),
  in the query or the body, with `400` "not supported here".

### Errors and limits

- `401 Invalid API key.` covers unknown, expired, revoked and ineligible keys,
  and keys of the other gateway mode.
- `429`: more than 120 reads or 60 writes a minute on one key, or more than 10
  refused keys a minute from one client address. A valid key is never held back by
  other refused keys.

## Audit and leaks

Every write made with a key adds an `auth.api_key_used` event naming the key. The
events and admin log entries of the write itself name it too (`via_key`).
Creation and revocation are recorded, and so is a known key being refused, at most
once a minute for each reason. Reads only update "last used", to within ten
minutes.

Keys are masked in log lines and error reports. Secret scanners can match
`cw(?:k|_live|_test)_[A-Za-z0-9_-]{43}`.
