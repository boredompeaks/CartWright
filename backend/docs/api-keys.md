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
- Changing or resetting your password revokes all your keys.
- Superuser accounts cannot have keys.
- `staff.manage` holders can list and revoke other people's keys, never read or
  create them.

## Integrators

```
Authorization: Api-Key cwk_...
```

Keys work only on these routes under `/api/v1`. Everywhere else, including
`account/`, the key is ignored and the request is anonymous.

| Route | Methods |
|---|---|
| `store/products/`, `store/products/{slug}/` | read, create, update, delete |
| `admin/inventory/adjustments/`, `store/products/inventory/adjustments/` | POST |
| `admin/products/bulk-price/`, `admin/products/bulk-stock/` | POST |
| `admin/orders/`, `admin/orders/{id}/` | GET |
| `admin/orders/{id}/fulfill/`, `.../cancel/`, `.../refund/` | POST |
| `admin/health/` | GET |

### Retrying safely

Stock adjustment, bulk stock, bulk price and fulfil require an
`Idempotency-Key` header (at most 128 characters), one value per intended
action. Refunds require it for every caller.

- Retry with the same value and body: the first answer comes back and nothing
  happens twice.
- Same value, different request: `409`.
- A refused request (4xx) is not remembered, so it can be corrected and resent.
- Values are per staff member, so they survive rotating the key.

Answers are those of the original call; read the resource again for its current
state.

Two calls behave differently:

- Creating a product takes no `Idempotency-Key`. After a lost response, list the
  products before resending, or you may create it twice.
- Once a refund is processed, its `Idempotency-Key` returns that refund even if
  the new request names another amount. No money moves; use a new value for a new
  refund.

### Errors and limits

- `401 Invalid API key.` covers unknown, expired, revoked and ineligible keys.
- `429`: more than `THROTTLE_API_KEY_RATE` (120/min) requests on one key, or more
  than `THROTTLE_API_KEY_FAILURE_RATE` (10/min) refused keys from one client
  address.

## Audit and leaks

Every write made with a key adds an `auth.api_key_used` event naming the key's id
and prefix; its request id matches the events the write itself recorded.
Creation and revocation are recorded too. Reads only update "last used", to
within ten minutes. Secret scanners can match `cwk_[A-Za-z0-9_-]{43}`.
