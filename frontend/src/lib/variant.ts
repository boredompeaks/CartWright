import type { CartItem, Product, ProductVariant } from "./types";

function variantSize(variant: ProductVariant): string | null {
  if (variant.size_value) {
    return `${Number(variant.size_value)} ${variant.size_unit || "ml"}`;
  }
  return variant.name === "Default" ? null : variant.name;
}

/** The named variant's size, else every size on offer; "" when unknown. */
export function sizeLabel(product: Product, variantId?: number | null): string {
  const shown = product.variants.filter(
    (variant) =>
      variant.is_active && (variantId == null || variant.id === variantId),
  );
  return [...new Set(shown.map(variantSize).filter(Boolean))].join(" / ");
}

/** What checkout charges for the line: its variant's price, else the cheapest. */
export function linePrice({ product, variant }: CartItem): string | null {
  if (variant == null) return product.price;
  return product.variants.find((row) => row.id === variant)?.price ?? null;
}

export function lineStock({ product, variant }: CartItem): number {
  const named = product.variants.find((row) => row.id === variant);
  return named ? named.stock : product.stock;
}
