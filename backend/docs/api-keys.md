# Staff API keys

A key lets a script, integration or plugin call the REST API as one staff member.

## Staff

Create and revoke keys under **API keys** in the admin (`/admin/api-keys/`).

- A key can do what your roles allow **at the moment of each request**. A role
  change, deactivation or losing staff status applies to the next request; one
  already running finishes.
- Creating a key needs multi-factor authentication on your account and a fresh
  code. Only roles that are subject to MFA can set it up, so other roles cannot
  create keys.
- The key is shown once. Only a hash and the first 12 characters are kept.
- It expires after 90 days unless you choose otherwise (at most 365).
- Changing, resetting or disabling your password revokes all your keys, and so
  does disabling or re-enrolling MFA, or being deactivated or losing staff
  status. Revoked keys never come back: create new ones. (A direct database or
  bulk `update()` change sends no event: the key is refused while the account is
  ineligible, but is not revoked.)
- Superuser accounts cannot have keys.
- `staff.manage` holders can list and revoke other people's keys, never read or
  create them.

## Integrators

```
Authorization: Api-Key cwk_...
```

Keys work only on these routes under `/api/v1`. Everywhere else, including
`account/` and the admin, a request that carries a key is refused with `401`.

| Route | Methods |
|---|---|
| `store/products/`, `store/products/{slug}/` | read, create, update, delete |
| `admin/inventory/adjustments/`, `store/products/inventory/adjustments/` | POST |
| `admin/products/bulk-price/`, `admin/products/bulk-stock/` | POST |
| `admin/orders/`, `admin/orders/{id}/` | GET |
| `admin/orders/{id}/fulfill/`, `.../cancel/`, `.../refund/` | POST |
| `admin/health/` | GET |

### Retrying safely

Every write made with a key (product create, update and delete, stock
adjustment, bulk stock and price, fulfil, cancel, refund) requires an
`Idempotency-Key` header, one value per intended action: at most 128 characters
from `A-Z a-z 0-9 . _ : -`. Signed-in (JWT) callers may send it on the same
routes and get the same protection.

- Retry with the same value and body: the first answer comes back and nothing
  happens twice. Uploaded files are compared by content.
- Same value, different request: `409`.
- A refused request (4xx) is not remembered, so it can be corrected and resent.
- Values are per staff member, so they survive rotating the key.
- Values are remembered for 30 days; a daily purge
  (`purge_notification_outbox`) then removes them and a reused value runs as a
  new request.

Answers are those of the original call; read the resource again for its current
state.

Refunds keep their own rule, for every caller: the value belongs to the refund
it produced, for as long as the refund exists. Resending it with another amount
or reason is refused (`409`).

Fulfil takes `{"to_status": "shipped"}`, the step you mean, and requires it from
a key. Anything but the order's next step is a `409` that changes nothing, so a
retry under a new value cannot ship and then deliver.

### Trying a bulk write first

`bulk-price` and `bulk-stock` accept `?dry_run=true`: the same checks and
permissions, `preview` with each item's current and resulting value, and nothing
written or audited. It needs no `Idempotency-Key`. Prices and stock can still
change before the real call.

### Errors and limits

- `401 Invalid API key.` covers unknown, expired, revoked and ineligible keys.
- `429`: more than 120 requests a minute on one key, or more than 10 refused
  keys a minute from one client address. A valid key is never held back by
  other refused keys.

## Audit and leaks

Every write made with a key adds an `auth.api_key_used` event naming the key's id
and prefix; its request id matches the events the write itself recorded.
Creation and revocation are recorded too. Reads only update "last used", to
within ten minutes. Secret scanners can match `cwk_[A-Za-z0-9_-]{43}`.
