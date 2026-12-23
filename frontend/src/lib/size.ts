// Product.size is a bare number; a store that sells by volume or weight
// names its unit at build time.
const unit = process.env.NEXT_PUBLIC_SIZE_UNIT?.trim();

export function sizeValue(size: number): string {
  return unit ? `${size} ${unit}` : String(size);
}

export function sizeLine(size: number): string {
  return unit ? sizeValue(size) : `Size ${size}`;
}
