# Tax seam

A policy-driven tax engine: one pure quoting core, a regime registry, an
owner-maintained rate table and an immutable per-order snapshot. GST (India)
is the first regime, EU-style VAT the second; downstream deploys add a regime
by registering a policy object, never by forking the engine.

Tax quoting is **off by default** (`TAX_POLICY_ENABLED=False`) and no policy
rows are seeded. Once a store enables it, an unresolvable rate refuses
checkout instead of charging zero. This deliberately tightens spec SC-2.1's
"zero tax with reason out_of_scope": a missing policy is a configuration
error, not a taxable-jurisdiction decision, and a zero is only ever an
explicit rule outcome (zero rate, exempt, reverse charge). Rounding is
per-line HALF_UP with the residual on the largest line, the statutory rule the
owner asked for; SC-2.2's HALF_EVEN remains the money core's rule and is
available per policy (`rounding_mode=half_even`).

## Layering: what lives where and why

| Layer | Module | Responsibility | Why there |
| --- | --- | --- | --- |
| Engine (pure) | `tax/policy.py` | `quote_tax`, rule matching, discount allocation, rounding and residual, place-of-supply resolver, return tax share | Values in, values out: no DB, network, clock or settings, so it is fast enough to run inside checkout's transaction and testable without a database |
| Seam | `tax/regimes.py` | `TaxRegime` policy objects, `register_regime`/`get_regime`/`registered_regimes`, GST and VAT subclasses | A regime is behaviour (defaults + hooks), so downstream extends by registration; the engine only consumes the resulting `TaxPolicy` value |
| Adapter | `tax/rates.py` | The only tax ORM read: effective `TaxPolicy`+`TaxRate` rows in one SQL statement -> pure `TaxPolicy` | Keeps I/O out of the engine and the read before checkout's locks |
| Adapter | `orders/tax.py` | Place-of-supply inputs, taxable lines (tax code + HSN), discount allocation, quote, snapshot write, reconciliation, refund tax share | Order-shaped glue belongs to the orders app, not the pure engine |
| Adapter | `orders/returns.py` | Adds the snapshot's exclusive tax share to a partial return's refund basis | Refunds read frozen money; they never re-quote |
| Env/config | `config/settings.py` | `TAX_POLICY_ENABLED` (off), `TAX_REGIME` (IN-GST), `TAX_SELLER_JURISDICTION`, `TAX_DEFAULT_COUNTRY` | Deployment knobs only; rates are rows, not settings |
| Admin | `tax/admin.py` | `TaxPolicy`/`TaxRate` editable (settings.manage); `orders/admin.py` renders `OrderTaxLine` view-only | Owners maintain rates; nobody edits history |
| Data | `orders/models.py` | `OrderTaxLine` snapshot, `Order.tax_amount`/`tax_inclusive`, `OrderItem.tax_amount` | The financial record lives beside the order it belongs to |

## Integration map

- **Checkout** (`orders/views/checkout.py`): the policy is resolved **pre-lock**
  (a plain read in `_place_order`); the pure `quote_tax` runs **inside** the
  checkout transaction after the shipping amount is final and before any order
  row exists. A refusal rolls the whole block back.
- **Order totals**: `Order.total_amount` keeps its meaning, "what the
  customer pays". Inclusive tax leaves it unchanged; exclusive tax is added
  once, before the COD cap is judged (the cap compares the post-tax payable).
- **OrderItem totals**: `OrderItem.subtotal` stays the frozen pre-tax line
  value; `OrderItem.tax_amount` is the line's share of the snapshot,
  reconciled per item against the snapshot rows.
- **Refunds/returns**: a partial return adds the exclusive tax share from the
  snapshot, using the rounded cumulative share so split returns cannot
  over-refund. A completing return sweeps the remaining balance, which
  includes tax by construction. The refund ceiling `refundable_remaining`
  (captured total) is unchanged.
- **Held captures**: refund the remaining captured amount; tax is inside it.
  No tax code runs there.
- **Refund requests**: a request naming items adds their frozen exclusive tax
  to the requested amount.
- **Serializers/OpenAPI**: `tax_amount`/`tax_inclusive` on the order and
  `tax_amount` on items are additive read-only fields.
- **Admin**: policy/rate tables editable; the snapshot view-only.
- **Dashboard/GMV**: see below.

## GMV and KPIs

Definitions, stated so every consumer uses the same words:

- **GMV (gross payable)** = sum of `Order.total_amount` over orders in the
  revenue statuses for the period. It **includes tax and shipping** because
  `total_amount` is what the customer pays. Refunds are reported separately
  (or as "net GMV" = GMV - processed refunds).
- **Net revenue (excl tax)** = sum of `(Order.total_amount - Order.tax_amount)`
  over the same orders, minus refunds net of the tax portion they returned.
  Tax is pass-through money: it must never count as revenue.

Recommendation (owner): report both, and any revenue-based license or
entitlement cap must use **net revenue**, never GMV.

In-tree check: `ops/services.py` derives its dashboard revenue from
`Order.total_amount` (minus processed refunds), so today it reports **gross
payable including tax and shipping**. With tax enabled it would count tax as
revenue; when the dashboard gains tax awareness it must subtract
`Order.tax_amount` (and add back the tax portion of refunds, derivable from
the snapshot). The fields are exposed for exactly that subtraction. The GMV
metering code in the telemetry stack is a separate, unmerged stack and is not
touched here; this document is the contract it must follow.

## Who pays the tax

The **customer pays** it: inside the price when the policy is inclusive, added
on top when exclusive. The **merchant collects and remits** it. **Reverse
charge** shifts the liability to a registered B2B buyer: the snapshot records
the full rate, `tax_amount` may be zero, and `reverse_charge=True` plus a note
says why. The hook is present and **off by default**
(`reverse_charge_enabled=False` on the policy).

## Product slab resolution and override precedence

1. `tax_code`: `ProductVariant.tax_code`, else `Product.tax_code`, else
   `standard` (the regime's `resolve_tax_code` hook).
2. `hsn_code`: `ProductVariant.hsn_code`, else `Product.hsn_code`, else empty
   (GST resolves it; VAT has no HSN and returns empty).
3. Matching rules for the line: `TaxRate` rows of the selected policy whose
   `tax_code` equals the line's and whose `hsn_code` is empty or a prefix of
   the line's HSN. Per tax component, only the **longest** matching HSN prefix
   applies; components with no HSN-specific row keep their generic row. Two
   rows for one component may coexist only with disjoint targets (merchandise
   vs shipping); overlapping rows are refused by validation and fail closed
   in the engine.
4. The policy itself: most specific `place_of_supply` (state over country),
   then latest `effective_from`, then highest `version`; an exact tie is
   refused as ambiguous. A selected policy with no rate rows is refused, never
   silently replaced by a broader policy. Place of supply is the ship-to for
   goods (the customer's registration jurisdiction for B2B services), with GST
   state names normalized to state codes.

One order, one currency: the engine reads the order currency, never converts,
and there is no exchange rate anywhere in the seam.
