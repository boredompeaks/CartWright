const formatter = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
});

/** Display-only: server-provided money strings, never arithmetic. */
export function formatINR(value: string | number): string {
  const n = typeof value === "string" ? Number(value) : value;
  if (Number.isNaN(n)) return String(value);
  return formatter.format(n);
}

/** As `formatINR`, in the currency of the row the amount was read from. */
export function formatMoney(value: string, currency = "INR"): string {
  const n = Number(value);
  if (Number.isNaN(n)) return value;
  return new Intl.NumberFormat("en-IN", { style: "currency", currency }).format(n);
}
