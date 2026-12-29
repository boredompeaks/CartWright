# Cartwright

Cartwright is a headless commerce core for one store: a REST API, a staff admin,
background workers and a PostgreSQL database, built on Django. **The core is what
you deploy.** The Next.js storefront in `frontend/` is a reference client to
read, copy or replace; the core runs without it.

Version: `0.1.0` ([`VERSION`](VERSION)).

## Measured facts

| Fact | Figure | Source and conditions |
|---|---|---|
| Backend tests on PostgreSQL 17 | 5,982 ran; passed, with 1 skipped and 2 expected failures | [CI run 51933776031](https://github.com/boredompeaks/CartWright/actions/runs/51933776031), commit `2c5a2f9b` merged with `main`, 26 December 2026; the payment gateway is faked |
| Backend coverage, statements and branches | 97.47% (CI fails under 90%) | same run |
| API surface | 62 paths, 77 operations | [`backend/docs/openapi.yaml`](backend/docs/openapi.yaml); CI fails when it differs from the code |
| Two buyers, one unit left | one checkout answers 201 and the other 409; of two payment verifications, one captures and one is refused | [`backend/tests/test_e2e_concurrency.py`](backend/tests/test_e2e_concurrency.py), in the same run; two concurrent requests, not a load test |

No throughput, latency or memory figures are published here.

## What is included

- **API** (`/api/v1/`): catalogue with variants, session cart, guest and account
  checkout, coupons, stock reservations, payments, shipping rates and shipments,
  returns, refunds, customer accounts.
- **Admin** (`/admin/`): catalogue, stock, orders, refunds, staff roles, audit
  log. Staff sign in with a second factor.
- **Workers**: a Celery worker and scheduler for email, reservation expiry and
  payment recovery, on Redis.
- **Integrations**: a Razorpay payment adapter (others plug into the same
  interface) and courier adapters. See [`INTEGRATION.md`](INTEGRATION.md).
- **Operations**: Docker Compose stack, release script with migrations,
  `/health/`, backup and restore-drill scripts.

## Quick start

```bash
git clone https://github.com/boredompeaks/CartWright.git && cd CartWright
./scripts/init.sh
```

The script creates a local-trial `.env`, builds and starts the store, waits for
the health check, seeds shipping methods, and offers to create the admin.

Needs Docker with Compose, `openssl`, `curl` and bash (Git Bash on Windows).

Safe to run again: it never changes an existing `.env`.

Then follow [`QUICKSTART.md`](QUICKSTART.md) for the first test order and the
checklist before real orders.

## Install the core

[`INSTALL.md`](INSTALL.md), "Install the core".

## Upgrading

[`INSTALL.md`](INSTALL.md), "Upgrading". Read it before updating a running
install: `docker compose up` does not migrate the database.

## Limits

- **No GST invoices.** The tax engine can record tax lines on an order; the core
  does not produce invoice documents.
- **Tax is off** until you set `TAX_POLICY_ENABLED` and enter your own rates
  ([`backend/docs/tax.md`](backend/docs/tax.md)).
- **Automatic refunds are off.** When money is captured for an order the store
  cannot fulfil, staff refund it
  ([held payments](backend/docs/held-payments.md)).
- **Cash on delivery is off.** `COD_ENABLED=true` turns it on; read
  [the operator guide](backend/docs/deploy-runbook.md#cash-on-delivery) first.
- **One store per deployment**: one catalogue, one set of store settings and one
  currency (`DEFAULT_CURRENCY`, `INR` unless set). There is no multi-tenancy.
- **Without a storefront**, the admin cannot stock a product that has two or
  more variants, and staff who are not superusers cannot enrol their second
  factor in a browser. Both are done
  [through the API](INTEGRATION.md#using-the-api-without-a-storefront).
- **No payment page.** A client of yours collects the payment with the gateway's
  checkout; the core creates the payment and verifies it.

## Licence

[`LICENSE`](LICENSE) is the **Business Source License 1.1**. It is
source-available, not an OSI open-source licence.

- Evaluation and demos (development, testing, proofs of concept, showing a demo
  store to a client) need no commercial licence, as long as no real payments or
  customer orders are taken.
- One live store selling your own goods or services is free up to 500 completed
  orders per calendar month, with no sales limit. Over that, you have 60 days to
  get a commercial licence or return below it. That period is available once in
  any 12 months; pass the limit again within them and you need a commercial
  licence to keep running above it.
- **A client store, paid or unpaid, needs a commercial licence.** So does hosting
  it as a service for third parties, or a larger or additional store.
- Each version changes to Apache 2.0 four years after it is first made publicly
  available under this licence.

[`LICENSING.md`](LICENSING.md) is a plain-language summary; `LICENSE` governs.
Commercial licensing: Uzair Malkani, biochem1981@gmail.com.

## Documentation

| Document | For |
|---|---|
| [`QUICKSTART.md`](QUICKSTART.md) | first paid test order |
| [`INSTALL.md`](INSTALL.md) | install, deployment settings, backup, upgrade |
| [`INTEGRATION.md`](INTEGRATION.md) | API use without a storefront, payment webhook, extension points |
| [`backend/docs/openapi.yaml`](backend/docs/openapi.yaml) | API schema (staff-only live UI at `/api/v1/schema/swagger-ui/`) |
| [`backend/docs/api-contract.md`](backend/docs/api-contract.md) | permissions and idempotency, which the schema does not show |
| [`backend/docs/api-keys.md`](backend/docs/api-keys.md) | staff API keys for scripts and integrations |
| [`backend/docs/architecture.md`](backend/docs/architecture.md) | how the pieces fit |
| [`backend/docs/deploy-runbook.md`](backend/docs/deploy-runbook.md) | operating a deployment |
| [`backend/docs/runbook-incident-recovery.md`](backend/docs/runbook-incident-recovery.md) | incidents |
| [`monitoring/README.md`](monitoring/README.md) | optional monitoring stack |
| [`cli/README.md`](cli/README.md) | launcher for published images |
| [`backend/docs/README.md`](backend/docs/README.md) | every other backend doc, by task |
| [`SECURITY.md`](SECURITY.md) | reporting a vulnerability |
| [`CONTRIBUTING.md`](CONTRIBUTING.md), [`RELEASING.md`](RELEASING.md) | working on Cartwright |

## Reference storefront

Optional. With the core running, and Node 22:

```bash
# from frontend/
npm install
npm run dev        # http://localhost:3000
```

> Some deployment identifiers (image, compose network, backup filenames,
> database users) still carry an earlier project name.
