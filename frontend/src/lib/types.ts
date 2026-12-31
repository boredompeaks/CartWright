/** One note in a pyramid tier, with optional provenance copy. */
export type OlfactoryNote = {
  name: string;
  detail?: string;
};

/**
 * Optional by design: GET does not publish tiers yet, and the PDP must never
 * invent them from the free-text description.
 */
export type ProductNotes = {
  top?: OlfactoryNote[];
  heart?: OlfactoryNote[];
  base?: OlfactoryNote[];
};

export type ProductVariant = {
  id: number;
  name: string;
  sku: string;
  price: string | null;
  stock: number;
  is_active: boolean;
  size_value: string | null;
  size_unit: string;
};

export type Product = {
  id: number;
  name: string;
  slug: string;
  description: string;
  /** Decimal string: format for display, never do money math client-side. */
  /** The cheapest active variant; null when none is priced. */
  price: string | null;
  stock: number;
  variants: ProductVariant[];
  category: string;
  /** Relative /media/ path or null; resolve with mediaUrl(). */
  image: string | null;
  created_at: string;
  /** Absent from the API today; drives the optional pyramid section. */
  notes?: ProductNotes;
};

export type CartItem = {
  id: number;
  product: Product;
  /** Variant id; null on a line added without one. */
  variant: number | null;
  quantity: number;
  created_at: string;
};

export type Cart = {
  /** Null only on the empty boot GET, which mints no cart. */
  id: number | null;
  /** Exposed by the backend but deliberately ignored by the frontend. */
  session_id: string;
  items: CartItem[];
  created_at: string | null;
  updated_at: string | null;
};

export type ProductPage = {
  count: number;
  total_pages: number;
  current_page: number;
  next_page: boolean;
  previous_page: boolean;
  results: Product[];
};

export type OrderItem = {
  id: number;
  product: number | null;
  product_name: string;
  price: string;
  quantity: number;
  subtotal: string;
};

export type OrderStatus =
  | "pending"
  | "confirmed"
  | "shipped"
  | "delivered"
  | "cancelled";

export type TaxComponent = {
  tax_kind: string;
  /** Percent, as the server spells it ("9", "2.5"). */
  rate: string;
  amount: string;
};

export type Order = {
  id: number;
  /** Customer-facing reference; tracking keys on this. */
  order_number: string;
  user: number;
  full_name: string;
  phone: string;
  address: string;
  city: string;
  state: string;
  pincode: string;
  status: OrderStatus;
  coupon: string | null;
  discount_amount: string;
  total_amount: string;
  payment_method?: "prepaid" | "cod";
  payment_status?: string;
  shipping_method_code?: string;
  tax_inclusive?: boolean;
  /** Present only when the order carries tax. */
  tax_components?: TaxComponent[];
  currency?: string;
  items: OrderItem[];
  created_at: string;
  updated_at: string;
};

export type ShipmentEvent = {
  status: string;
  occurred_at: string;
};

export type Shipment = {
  order_number: string;
  status: string;
  carrier: string;
  /** Provider slug code, or null when the parcel is unlinked. */
  provider: string | null;
  tracking_number: string;
  /** Operator-configured URL — render only through safeExternalUrl(). */
  tracking_url: string | null;
  estimated_delivery: string | null;
  events: ShipmentEvent[];
};

export type CouponPreview = {
  coupon: string;
  subtotal: string;
  discount: string;
  final_total: string;
};

export type PaymentSession = {
  order_id: number;
  razorpay_order_id: string;
  /** Paise. */
  amount: number;
  amount_in_rupees: string;
  currency: string;
  key_id: string;
};
