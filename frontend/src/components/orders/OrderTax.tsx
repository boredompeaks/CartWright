import { formatINR, formatMoney } from "@/lib/money";
import type { Order, TaxComponent } from "@/lib/types";

const label = (c: TaxComponent) => `${c.tax_kind.toUpperCase()} (${c.rate}%)`;

/** One currency per summary: a taxed order's amounts all follow its own. */
export function orderMoney(order: Order): (value: string | number) => string {
  return order.tax_components?.length
    ? (value) => formatMoney(String(value), order.currency)
    : formatINR;
}

/** Exclusive tax: one line per component, part of the sum to the total. */
export function exclusiveTax(order: Order): TaxComponent[] {
  return order.tax_inclusive === false ? (order.tax_components ?? []) : [];
}

export function ExclusiveTaxRows({ order }: { order: Order }) {
  return exclusiveTax(order).map((c) => (
    <div key={`${c.tax_kind}-${c.rate}`} className="flex justify-between gap-4">
      <dt className="text-ink-secondary">{label(c)}</dt>
      <dd className="tabular-nums lining-nums">
        {formatMoney(c.amount, order.currency)}
      </dd>
    </div>
  ));
}

/** Inclusive tax is already in the total: a note, never a line to add. */
export function InclusiveTaxNote({ order }: { order: Order }) {
  const components = order.tax_components;
  if (!order.tax_inclusive || !components?.length) return null;
  return (
    <p className="mt-2 text-xs text-ink-secondary tabular-nums lining-nums">
      Total includes tax:{" "}
      {components
        .map((c) => `${label(c)} ${formatMoney(c.amount, order.currency)}`)
        .join(" · ")}
    </p>
  );
}
