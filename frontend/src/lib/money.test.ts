import { describe, expect, it } from "vitest";
import { formatINR, formatMoney } from "./money";

describe("formatINR", () => {
  it("formats API money strings with Indian digit grouping", () => {
    expect(formatINR("1800")).toBe("₹1,800.00");
    expect(formatINR("2000.00")).toBe("₹2,000.00");
    expect(formatINR("1199999")).toBe("₹11,99,999.00");
  });

  it("keeps paise", () => {
    expect(formatINR("1199.5")).toBe("₹1,199.50");
    expect(formatINR("0.05")).toBe("₹0.05");
  });

  it("accepts numbers (display arithmetic results only)", () => {
    expect(formatINR(0)).toBe("₹0.00");
  });

  it("never invents money — garbage in, garbage out", () => {
    expect(formatINR("not-a-price")).toBe("not-a-price");
  });
});

describe("formatMoney", () => {
  it("does not round a stored amount finer than the currency's unit", () => {
    expect(formatMoney("1000.60", "JPY")).toBe("JP¥1,000.6");
    expect(formatMoney("1000", "JPY")).toBe("JP¥1,000");
  });

  it("falls back to rupees on a blank or malformed code", () => {
    expect(formatMoney("10.00", "")).toBe("₹10.00");
    expect(formatMoney("10.00", "??")).toBe("₹10.00");
  });
});
