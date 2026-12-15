import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  addToCart,
  applyCartCoupon,
  deleteCartItem,
  getCart,
  patchCartItem,
  removeCartCoupon,
} from "./cart-api";
import { API_BASE } from "./config";
import { setGuestToken } from "./guest-token";
import {
  applyCoupon,
  checkout,
  createPayment,
  fetchGuestOrder,
  fetchOrder,
  fetchOrderHistoryPage,
  verifyPayment,
} from "./orders-api";
import { trackShipments } from "./tracking-api";

/**
 * PR3b cutover pins (#79): cart/orders/shipping callers target the v1 store
 * twins exactly (legacy cart/orders/shipping paths -> /api/v1/store/...),
 * with methods, payloads and response handling unchanged. The estimate
 * call inside CheckoutView is pinned by source needle below (rendering the
 * full checkout tree to stub one blur-triggered fetch is disproportionate).
 */

const srcDir = fileURLToPath(new URL("..", import.meta.url));

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

type Call = { url: string; init: RequestInit };

function stubFetch() {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      calls.push({ url: String(input), init: init ?? {} });
      return jsonResponse({
        shipments: [],
        count: 0,
        total_pages: 1,
        current_page: 1,
        next_page: false,
        previous_page: false,
        results: [],
      });
    }),
  );
  return calls;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("cart v1 paths", () => {
  it("hits the exact v1 cart endpoints with unchanged methods", async () => {
    const calls = stubFetch();

    await getCart();
    await addToCart(1, 2);
    await patchCartItem(5, 3);
    await deleteCartItem(5);
    await applyCartCoupon("SAVE10");
    await removeCartCoupon();

    expect(calls.map((c) => c.url)).toEqual([
      `${API_BASE}/api/v1/store/cart/`,
      `${API_BASE}/api/v1/store/cart/`,
      `${API_BASE}/api/v1/store/cart/5/`,
      `${API_BASE}/api/v1/store/cart/5/`,
      `${API_BASE}/api/v1/store/cart/coupon/`,
      `${API_BASE}/api/v1/store/cart/coupon/`,
    ]);
    expect(calls.map((c) => c.init.method ?? "GET")).toEqual([
      "GET",
      "POST",
      "PATCH",
      "DELETE",
      "POST",
      "DELETE",
    ]);
    expect(JSON.parse(calls[1].init.body as string)).toEqual({
      product_id: 1,
      quantity: 2,
    });
    expect(JSON.parse(calls[4].init.body as string)).toEqual({ code: "SAVE10" });
  });
});

describe("orders v1 paths", () => {
  it("hits the exact v1 order endpoints with unchanged payloads", async () => {
    const calls = stubFetch();

    await applyCoupon("SAVE10");
    await checkout({
      full_name: "E2E Tester",
      phone: "9876543210",
      address: "1 Test Lane",
      city: "Mumbai",
      state: "Maharashtra",
      pincode: "400001",
    });
    await createPayment(7);
    await verifyPayment({
      razorpay_order_id: "order_1",
      razorpay_payment_id: "pay_1",
      razorpay_signature: "sig_1",
      order_id: 7,
    });
    await fetchOrderHistoryPage(2, 10);
    await fetchOrder(7);

    expect(calls.map((c) => c.url)).toEqual([
      `${API_BASE}/api/v1/store/orders/apply-coupon/`,
      `${API_BASE}/api/v1/store/orders/checkout/`,
      `${API_BASE}/api/v1/store/orders/payment/`,
      `${API_BASE}/api/v1/store/orders/payment/verify/`,
      `${API_BASE}/api/v1/store/orders/?page=2&page_size=10`,
      `${API_BASE}/api/v1/store/orders/7/`,
    ]);
    expect(JSON.parse(calls[2].init.body as string)).toEqual({ order_id: 7 });
    expect(JSON.parse(calls[3].init.body as string)).toEqual({
      razorpay_order_id: "order_1",
      razorpay_payment_id: "pay_1",
      razorpay_signature: "sig_1",
      order_id: 7,
    });
  });

  it("fetchGuestOrder hits the exact v1 guest endpoints, token header-only", async () => {
    const store = new Map<string, string>();
    vi.stubGlobal("window", {
      sessionStorage: {
        getItem: (key: string) => store.get(key) ?? null,
        setItem: (key: string, value: string) => void store.set(key, String(value)),
        removeItem: (key: string) => void store.delete(key),
      },
    });
    // Low-entropy on purpose, matching guest-token.test.ts fixtures.
    setGuestToken("test-guest-token-fixture");
    const calls = stubFetch();

    await fetchGuestOrder();
    await fetchGuestOrder("ORD-1001");

    expect(calls.map((c) => c.url)).toEqual([
      `${API_BASE}/api/v1/store/orders/guest/`,
      `${API_BASE}/api/v1/store/orders/guest/ORD-1001/`,
    ]);
    for (const call of calls) {
      expect(
        (call.init.headers as Record<string, string>)["X-Guest-Order-Token"],
      ).toBe("test-guest-token-fixture");
    }
  });
});

describe("shipping v1 path", () => {
  it("trackShipments GETs the exact v1 track path", async () => {
    const calls = stubFetch();

    await trackShipments("ORD-1001", "tok-abc");

    expect(calls.map((c) => c.url)).toEqual([
      `${API_BASE}/api/v1/store/shipping/track/ORD-1001/`,
    ]);
    expect(calls[0].init.method).toBe("GET");
  });
});

describe("no legacy literal remains in cart/orders/shipping runtime files", () => {
  const expected: Array<[string, string[]]> = [
    [
      "lib/cart-api.ts",
      [
        "/api/v1/store/cart/",
        "/api/v1/store/cart/${itemId}/",
        "/api/v1/store/cart/coupon/",
      ],
    ],
    [
      "lib/orders-api.ts",
      [
        "/api/v1/store/orders/apply-coupon/",
        "/api/v1/store/orders/checkout/",
        "/api/v1/store/orders/payment/",
        "/api/v1/store/orders/payment/verify/",
        "/api/v1/store/orders/?${params}",
        "/api/v1/store/orders/${orderId}/",
        "/api/v1/store/orders/guest/${encodeURIComponent(orderNumber)}/",
        "/api/v1/store/orders/guest/",
      ],
    ],
    ["lib/tracking-api.ts", ["/api/v1/store/shipping/track/${encodeURIComponent("]],
    [
      "components/checkout/CheckoutView.tsx",
      ["/api/v1/store/shipping/estimate/?state="],
    ],
  ];

  for (const [rel, needles] of expected) {
    it(`${rel} carries only v1 api paths`, () => {
      const source = readFileSync(join(srcDir, rel), "utf8");
      // Built by join so this pin does not itself contain the banned prefix.
      const legacyApi = new RegExp(["/", "api/", "(?!v1/)"].join(""));
      expect(source).not.toMatch(legacyApi);
      for (const needle of needles) expect(source).toContain(needle);
    });
  }
});
