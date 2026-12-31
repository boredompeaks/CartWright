const formatter = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
});

/** A decimal string of at most two places, as an integer of hundredths. */
export function toHundredths(value: string): number {
  const [whole, fraction = ""] = value.split(".");
  return Number(whole) * 100 + Number(fraction.padEnd(2, "0").slice(0, 2));
}

/** Display-only: server-provided money strings, never arithmetic. */
export function formatINR(value: string | number | null): string {
  if (value === null) return "Price unavailable";
  const n = typeof value === "string" ? Number(value) : value;
  if (Number.isNaN(n)) return String(value);
  return formatter.format(n);
}

/** As `formatINR`, in the currency of the row the amount was read from. */
export function formatMoney(value: string, currency = "INR"): string {
  const n = Number(value);
  if (Number.isNaN(n)) return value;
  // A blank or malformed stored code would make Intl throw and blank the page.
  const options = {
    style: "currency",
    currency: /^[a-z]{3}$/i.test(currency) ? currency : "INR",
  } as const;
  const usual = new Intl.NumberFormat("en-IN", options).resolvedOptions();
  // A historical amount finer than its currency's unit is shown, not rounded.
  const stored = Number(n.toFixed(2)).toString().split(".")[1]?.length ?? 0;
  return new Intl.NumberFormat("en-IN", {
    ...options,
    maximumFractionDigits: Math.max(usual.maximumFractionDigits ?? 2, stored),
  }).format(n);
}
