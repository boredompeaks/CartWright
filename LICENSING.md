# Licensing

Cartwright is **source-available**, not open source. It is licensed under the
[Business Source License 1.1](LICENSE) (BSL 1.1), with Apache License 2.0 as
the Change License.

The short version: you can read, run, modify, and share the code freely for
non-production work. Small single-brand stores can also run it in production
for free. Agencies deploying it for clients, hosted/multi-tenant services,
and production above the volume limits need a commercial license.

Full terms are in [`LICENSE`](LICENSE). This page is a plain-language summary,
not a substitute for it.

## What is free

**Non-production use** - local development, testing, security review, and
internal proof-of-concept deployments.

**Limited production use** - no charge, only if *all* of these hold:

- you are an individual or single-brand merchant,
- you run at most one live storefront instance,
- you sell only your own physical or digital goods,
- GMV through the Licensed Work is at most **INR 2,00,000 per calendar month**
  **or** you complete at most **500 completed orders per calendar month**,
  whichever limit is reached first (INR is the base currency for the GMV
  threshold), and
- the built-in metering stays intact (see below).

"Production Use" means any deployment that processes live customer traffic,
real payments, or live order/inventory operations.

## Metering and telemetry integrity

For free limited **Production Use**, the built-in license verification,
entitlement metering, feature gating, telemetry reporting, and compliance
snapshot mechanisms are part of the grant. Removing, altering, disabling,
blocking, or circumventing any of them in connection with Production Use
voids the Additional Use Grant immediately and is a breach of the License
for that production use. This condition applies to Production Use only: it
does not restrict non-production use (including security evaluation),
provided a version modified for non-production use is not then used in
Production Use under the free grant. The amended limits and metering
condition apply only to versions first distributed under the amended
`LICENSE`; they are not retroactive to prior versions.

That telemetry is deliberately narrow: the telemetry beat described in
[`docs/telemetry.md`](docs/telemetry.md) sends only the 12 aggregate fields
in [`contracts/telemetry-v1.json`](contracts/telemetry-v1.json) - monthly
GMV in integer paise, completed-order count, active deployment count, and
license/compliance state. It sends no customer names, emails, addresses,
phone numbers, store URLs, IP addresses, or payment credentials, and the
receiving Worker is specified not to read or store IP headers (Cloudflare's
network may transiently process the connection IP at the edge to route the
TLS connection — that transient edge processing is outside the
application's control; see [`docs/telemetry.md`](docs/telemetry.md)). A
signed compliance snapshot covers deployments that are air-gapped or
offline.
Read [`docs/telemetry.md`](docs/telemetry.md) before relying on this
summary; [`LICENSE`](LICENSE) controls.

> **Status:** the receiving Worker is a separate repo/service on a feature
> branch and is **not live until deployed and configured**; the client's
> default endpoint (`https://telemetry.cartwright.invalid/v1/beats`) is a
> `.invalid` placeholder. The sentences above describe the specified
> design, not current production processing.

## What needs a commercial license

- **Agency / studio / client deployment** - using, modifying, white-labeling,
  or deploying the work for a third-party client, or handing a forked instance
  to one.
- **Hosted or managed SaaS** - running it as a multi-tenant platform, hosted
  storefront builder, or managed commerce service for third parties.
- **Production above the limits** - more than one storefront, or GMV/order
  volume above the thresholds above.
- **Free production use without the built-in metering intact** - see
  "Metering and telemetry integrity" above.

Agency/studio/client deployments are **commercial-license only** under the
BSL Additional Use Grant; the free grant gives no agency or studio rights.
As a matter of commercial policy (not a free grant), a Studio commercial
license may allow unlimited client deployments with no GMV or order cap,
and telemetry usage logging may be used for billing insight under that
commercial license. Those studio terms belong in the commercial license and
product documentation, not in the free Additional Use Grant.

For a Single-Brand Commercial License, an Agency/Studio Unlimited-Client
License, or a Design Partner agreement, contact
**Uzair Malkani - biochem1981@gmail.com**.

## Why BSL

The goal is simple: the code stays visible and usable by small merchants and
developers, while the people who build a business by reselling or hosting it
pay for that right. That funds continued development instead of leaving it to
be cloned and redeployed by agencies for free.

## The future

Each released version converts to **Apache License 2.0** four years after it
is first made publicly available under the BSL (the Change Date). Once a
version converts, the BSL restrictions for that version end.

## Contributions

Contributions are accepted under the project's terms. If you contribute on
behalf of an agency or a hosted service, read the Additional Use Grant in
[`LICENSE`](LICENSE) first.
