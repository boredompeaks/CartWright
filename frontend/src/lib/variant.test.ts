import { describe, expect, it } from "vitest";
import { formatINR } from "./money";
import type { CartItem } from "./types";
import { linePrice, lineStock, sizeLabel } from "./variant";

const variant = (id: number, size: string, price: string, stock: number) => ({
  id,
  name: `${size} ml`,
  sku: `s-${id}`,
  price,
  stock,
  is_active: true,
  size_value: `${size}.00`,
  size_unit: "ml",
});

const item = (variantId: number | null): CartItem => ({
  id: 1,
  quantity: 1,
  created_at: "",
  variant: variantId,
  product: {
    id: 1,
    name: "Oud",
    slug: "oud",
    description: "",
    price: "500.00",
    stock: 12,
    category: "c",
    image: null,
    created_at: "",
    variants: [variant(1, "30", "500.00", 9), variant(2, "100", "900.00", 3)],
  },
});

describe("variant-derived line values", () => {
  it("prices, stocks and labels a named line by its own variant", () => {
    expect(linePrice(item(2))).toBe("900.00");
    expect(lineStock(item(2))).toBe(3);
    expect(sizeLabel(item(2).product, 2)).toBe("100 ml");
  });

  it("lists every size and the cheapest price when no variant is named", () => {
    expect(sizeLabel(item(null).product)).toBe("30 ml / 100 ml");
    expect(linePrice(item(null))).toBe("500.00");
  });

  it("never shows an unpriced product as free", () => {
    expect(formatINR(null)).toBe("Price unavailable");
  });
});
