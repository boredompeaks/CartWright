import { API_BASE } from "./config";
import { ApiError, apiFetch } from "./api";
import { getGuestToken, setGuestToken } from "./guest-token";
import type { CouponPreview, Order, OrderItem, PaymentSession } from "./types";

/**
 * Every field is verified against the backend's order projections; anything
 * the serializers do not ship is deliberately absent rather than invented.
 */
export type OrderItemRecord = OrderItem & {
  /** Frozen at checkout; empty string today. */
  sku: string;
  /** Frozen at checkout; mirrors the product name until variants ship. */
  variant_name: string;
  currency: string;
};

export type OrderRecord = Omit<Order, "items"> & {
  items: OrderItemRecord[];
  /** Empty on an account order. */
  guest_email?: string;
  /** Customer-facing reference; `id` stays in the URL/API only. */
  order_number: string;
  payment_status: string;
  fulfilment_status: string;
  shipping_amount: string;
  /** Frozen delivery-option code; `""` (never null) when no shipping was configured. */
  shipping_method_code: string;
  currency: string;
  paid_at: string | null;
  fulfilled_at: string | null;
  shipped_at: string | null;
  delivered_at: string | null;
  cancelled_at: string | null;
  refunded_at: string | null;
};

/**
 * Header only, never a path or query: a URL lands in access logs, history and
 * Referer, and this value is the whole authorization for the order's PII.
 */
export const GUEST_TOKEN_HEADER = "X-Guest-Order-Token";

/**
 * Explicit-submit only: the endpoint is unthrottled. The bearer is sent when
 * one exists so a signed-in customer prices their account cart.
 */
export function applyCoupon(code: string): Promise<CouponPreview> {
  return apiFetch<CouponPreview>("/api/v1/store/orders/apply-coupon/", {
    method: "POST",
    body: { code },
    auth: true,
  });
}

export type CheckoutPayload = {
  full_name: string;
  phone: string;
  address: string;
  city: string;
  state: string;
  pincode: string;
  coupon_code?: string;
  /** Server-priced method CODE; the client never sends money. */
  shipping_method?: string;
  /** Absent means online. */
  payment_method?: "cod";
  /** Guests only; an account order ignores it. */
  guest_email?: string;
  /** The total the shopper was shown; a different one answers 409. */
  expected_total?: string;
};

/** What a COD checkout would charge now; null means COD is not on offer. */
export async function fetchCodQuote(
  state: string,
  pincode: string,
  shippingMethod?: string,
): Promise<{ total: string; currency: string } | null> {
  const params = new URLSearchParams({ state, pincode, cod: "1" });
  if (shippingMethod) params.set("shipping_method", shippingMethod);
  const body = await apiFetch<{ currency: string; cod?: { total: string } | null }>(
    `/api/v1/store/shipping/estimate/?${params}`,
    { auth: true },
  );
  return body.cod ? { total: body.cod.total, currency: body.currency } : null;
}

type CheckoutResponse = Order & {
  /** Only on the minting 201 of a guest order; a replay never carries it. */
  guest_token?: string;
};

/**
 * Server computes the total. The JWT attaches only when held; an anonymous
 * caller names `guest_email`. A returned guest token is stashed.
 *
 * `idempotencyKey` is stable across retries of one attempt, so a replay
 * returns the original order (server cap 128 chars).
 */
export async function checkout(
  payload: CheckoutPayload,
  idempotencyKey?: string,
): Promise<Order & { guest_token?: string }> {
  const order = await apiFetch<CheckoutResponse>("/api/v1/store/orders/checkout/", {
    method: "POST",
    body: payload,
    auth: true,
    headers: idempotencyKey
      ? { "Idempotency-Key": idempotencyKey }
      : undefined,
  });
  if (order.guest_token) setGuestToken(order.guest_token);
  return order;
}

const guestHeaders = (guest: boolean) =>
  guest ? { [GUEST_TOKEN_HEADER]: getGuestToken() ?? "" } : undefined;

/** Idempotent per order — safe to call again for a retry of an unpaid order. */
export function createPayment(
  orderId: number,
  guest = false,
): Promise<PaymentSession> {
  return apiFetch<PaymentSession>("/api/v1/store/orders/payment/", {
    method: "POST",
    body: { order_id: orderId },
    auth: true,
    headers: guestHeaders(guest),
  });
}

export type VerifyResult = {
  message: string;
  order_id: number;
  status: string;
  razorpay_payment_id: string;
};

export function verifyPayment(
  payload: {
    razorpay_order_id: string;
    razorpay_payment_id: string;
    razorpay_signature: string;
    order_id: number;
  },
  guest = false,
): Promise<VerifyResult> {
  return apiFetch<VerifyResult>("/api/v1/store/orders/payment/verify/", {
    method: "POST",
    body: payload,
    auth: true,
    headers: guestHeaders(guest),
  });
}

/** Mails a one-time code to the order's inbox; the answer never says whether it matched. */
export function requestClaimCode(
  email: string,
  orderNumber: string,
): Promise<{ message: string }> {
  return apiFetch("/api/v1/store/orders/guest/recovery/", {
    method: "POST",
    body: { email, order_number: orderNumber },
  });
}

/** Spends the code; the order's token rotates and the new one is stored. */
export async function claimGuestOrder(
  orderNumber: string,
  code: string,
): Promise<void> {
  const order = await apiFetch<CheckoutResponse>("/api/v1/store/orders/guest/claim/", {
    method: "POST",
    body: { order_number: orderNumber, code },
  });
  if (order.guest_token) setGuestToken(order.guest_token);
}

/** Moves the held guest order into the signed-in account. */
export function claimIntoAccount(): Promise<OrderRecord> {
  return apiFetch<OrderRecord>("/api/v1/store/orders/guest/claim-account/", {
    method: "POST",
    auth: true,
    headers: guestHeaders(true),
  });
}

/** Order history uses the house page-number envelope. */
export type OrderHistoryPage = {
  count: number;
  total_pages: number;
  current_page: number;
  next_page: boolean;
  previous_page: boolean;
  results: OrderRecord[];
};

export function fetchOrderHistoryPage(
  page = 1,
  pageSize?: number,
): Promise<OrderHistoryPage> {
  const params = new URLSearchParams({ page: String(page) });
  if (pageSize !== undefined) params.set("page_size", String(pageSize));
  return apiFetch<OrderHistoryPage>(`/api/v1/store/orders/?${params}`, { auth: true });
}

export function fetchOrders(): Promise<OrderRecord[]> {
  return fetchOrderHistoryPage().then((page) => page.results);
}

/**
 * Owner-checked: one uniform 404 for unknown and foreign ids (the UI must not
 * distinguish them), 401 when signed out.
 */
export function fetchOrder(orderId: number): Promise<OrderRecord> {
  return apiFetch<OrderRecord>(`/api/v1/store/orders/${orderId}/`, { auth: true });
}

/**
 * A guest's own order, identified by the token alone (or with the order
 * number as a cross-check). Every miss returns the backend's one uniform 404,
 * mirrored locally when no token is held so the cases stay indistinguishable.
 *
 * Own transport because apiFetch cannot attach the guest header, and making
 * this credential a generic knob would be the wrong default.
 */
export async function fetchGuestOrder(
  orderNumber?: string,
): Promise<OrderRecord> {
  const token = getGuestToken();
  if (!token) throw new ApiError(404, "Order not found");

  const path = orderNumber
    ? `/api/v1/store/orders/guest/${encodeURIComponent(orderNumber)}/`
    : "/api/v1/store/orders/guest/";
  const res = await fetch(`${API_BASE}${path}`, {
    method: "GET",
    headers: { [GUEST_TOKEN_HEADER]: token },
    credentials: "include",
  });

  if (!res.ok) {
    let message = `Request failed (${res.status})`;
    try {
      const body: unknown = await res.json();
      if (
        body !== null &&
        typeof body === "object" &&
        typeof (body as { error?: unknown }).error === "string"
      ) {
        message = (body as { error: string }).error;
      }
    } catch {
      // empty body: keep the status fallback
    }
    throw new ApiError(res.status, message);
  }
  return (await res.json()) as OrderRecord;
}
