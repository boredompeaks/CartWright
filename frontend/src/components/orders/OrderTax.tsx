import { formatMoney } from "@/lib/money";
import type { Order, TaxComponent } from "@/lib/types";

const label = (c: TaxComponent) => `${c.tax_kind.toUpperCase()} (${c.rate}%)`;

/** Every amount of an order is in that order's currency. */
export function orderMoney(order: Order): (value: string | number) => string {
  return (value) => formatMoney(String(value), order.currency);
}

export function itemsSubtotal(order: Order): number {
  return order.items.reduce((sum, item) => sum + Number(item.subtotal), 0);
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
