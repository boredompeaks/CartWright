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
  snapshot, using rounded cumulative shares. A completing return sweeps the
  remaining balance. `refundable_remaining` is unchanged.
- **Refunded tax**: `Refund.tax_amount` is frozen when a refund becomes
  PROCESSED: a return or request naming items takes their frozen share, any
  other refund the rounded cumulative pro-rata share; untaxed orders are 0.
  Either share is held between the most this amount can contain and the tax the
  unrefunded amount cannot hold, so a full refund returns exactly all the tax.
- **Held captures**: refund the remaining captured amount; tax is inside it.
  No tax code runs there.
- **Refund requests**: a request naming items adds their frozen exclusive tax
  to the requested amount.
- **Serializers/OpenAPI**: `tax_amount`/`tax_inclusive` on the order and
  `tax_amount` on items are additive read-only fields.
- **Admin**: policy/rate tables editable; the snapshot view-only.
- **Dashboard/GMV**: see below.

## Configuration refusals

- The policy's `inclusive` flag decides; rate rows have none.
- IN-GST: `cgst` needs `sgst`/`utgst` on the same tax code and target, and the
  reverse. The admin refuses to save one half; checkout refuses to charge it.
- IN-GST: `igst` with `cgst`/`sgst`/`utgst`, or `sgst` with `utgst`, on one
  line is refused the same way.
- `place_of_supply` is stored as checkout spells it (`IN-Karnataka` becomes
  `IN-KA`); a place the regime does not know is refused at save.
- `currency` is stored upper-case; one checkout cannot charge is refused.
- `effective_from`/`effective_to` are calendar days in `TIME_ZONE` (default
  `UTC`), so under the default a new rate starts at 05:30 IST.
- IN-GST: `state` must be a known state or union territory (name or code),
  else checkout answers 400 on `state`.
- A fully discounted line has no taxable value: a zero total carries zero tax.
- `TAX_POLICY_ENABLED` without `TAX_DEFAULT_COUNTRY` and
  `TAX_SELLER_JURISDICTION` fails `manage.py check` (`tax.E001`).

## GST invoices

An invoice is created when the order ships (CGST s.31) and dated that day, by
the `issue_gst_documents` sweep (every minute under Celery beat; run it from
cron otherwise). Staff can print it from the order page before marking it
shipped; the customer gets `GET .../orders/<id>/invoice/` once shipped. It stays
available after refunds, which are recorded as credit notes. Orders shipped
before "Invoice orders shipped from" (Invoice settings) are left alone. Orders
the sweep cannot document are listed in the admin under "GST document problems",
with the reason, and are retried until fixed. Migrations cannot be reversed once
a number has been issued. Fonts: Noto, SIL OFL (`orders/fonts/`).

A credit note (`CN/YY-YY/NNNNNN`, `orders/credit_notes.py`) is created by the
same sweep and dated by the event: a processed refund, or for cash on delivery
(which has no refund record) a refused, cancelled or received-back parcel.
A note's total is the stored refund amount; cash returns are valued from the
invoice lines, and the return that completes the order includes shipping. Each
line is taxed at its invoiced rate. The note prints the refund's stored tax when
the lines can carry it at those rates, and the nearest figure they can when not;
the note that credits the last of an invoice takes exactly what is left.
`GET .../orders/<id>/credit-note/` and the order page give all of them as one PDF.

## GMV and KPIs

- **GMV (gross payable)**: sum of `Order.total_amount` over orders in the
  revenue statuses, tax and shipping included.
- **Revenue**: `total_amount - tax_amount - (refunded - refunded tax)` over the
  same orders, clamped at zero per order. Any revenue-based cap must use this,
  never GMV.

`ops/services.py` reports both from `get_stats()` and `get_sales_series()`; the
dashboard chart summary names GMV when tax is enabled.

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
4. The policy itself: most specific `place_of_supply` (state over country).
   Two policies of one place and currency must not overlap in time: saving one
   is refused, and so is pricing. End the old policy (`effective_to`) before
   the new one starts; neither date nor `version` picks a winner. PostgreSQL
   enforces this with an exclusion constraint (no extension needed); migration
   `tax.0002` stops and names any overlapping pairs already stored. A selected policy with no rate rows is refused, never
   silently replaced by a broader policy. Place of supply is the ship-to for
   goods (the customer's registration jurisdiction for B2B services), with GST
   state names normalized to state codes.

One order, one currency: the engine reads the order currency, never converts,
and there is no exchange rate anywhere in the seam.
