// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import CheckoutView from "../checkout/CheckoutView";
import OrderDetailView from "./OrderDetailView";
import OrdersListView from "./OrdersListView";

/** The server's frozen tax, on the pay step and the order detail page. */

const mocks = vi.hoisted(() => ({ order: null as unknown }));

vi.mock("@/lib/auth", () => ({
  useAuth: () => ({ status: "authenticated", userId: 7 }),
}));
vi.mock("@/lib/use-cart", () => ({
  useCart: () => ({
    data: {
      items: [
        {
          id: 1,
          quantity: 2,
          variant: null,
          product: { name: "Rose", price: "500.00", variants: [] },
        },
      ],
    },
    isPending: false,
    isError: false,
  }),
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn() }) }));
vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
  useQuery: () => ({ data: mocks.order, isPending: false, isError: false }),
}));
vi.mock("@/lib/orders-api", () => ({
  checkout: async () => mocks.order,
  fetchOrder: vi.fn(),
}));
vi.mock("@/lib/shipping-store", () => ({
  loadShipping: () => ({ state: "KA", pincode: "560001", phone: "9000000000" }),
  saveShipping: vi.fn(),
}));
vi.mock("../checkout/AddressForm", () => ({
  default: ({ initial, onSubmit }: { initial: unknown; onSubmit: (d: unknown) => void }) => (
    <button type="button" data-testid="continue-details" onClick={() => onSubmit(initial)} />
  ),
}));
vi.mock("../cart/CouponForm", () => ({ default: () => null }));
vi.mock("./ShipmentTracking", () => ({ default: () => null }));
vi.mock("../ProductImage", () => ({ default: () => null }));

const BASE = {
  id: 4,
  order_number: "CW-4",
  created_at: "2026-12-01T10:00:00Z",
  status: "confirmed",
  payment_status: "captured",
  fulfilment_status: "unfulfilled",
  discount_amount: "100.00",
  shipping_amount: "100.00",
  total_amount: "1000.00",
  currency: "INR",
  tax_inclusive: true,
  items: [
    { id: 1, product_name: "Rose", quantity: 2, price: "500.00", subtotal: "1000.00" },
  ],
};
const SPLIT = [
  { tax_kind: "cgst", rate: "9", amount: "90.00" },
  { tax_kind: "sgst", rate: "9", amount: "90.00" },
];
const EXCLUSIVE = {
  ...BASE,
  total_amount: "1180.00",
  tax_inclusive: false,
  tax_components: SPLIT,
};
const INCLUSIVE = {
  ...BASE,
  tax_components: [{ tax_kind: "vat", rate: "18", amount: "152.54" }],
};

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

async function click(testId: string) {
  await act(async () => {
    container.querySelector<HTMLButtonElement>(`[data-testid="${testId}"]`)!.click();
  });
}

const views = {
  "order detail": async () => {
    await act(async () => root.render(<OrderDetailView orderId={4} paymentSuccess={false} />));
  },
  "pay step": async () => {
    await act(async () => root.render(<CheckoutView />));
    await click("continue-details");
    await click("create-order");
  },
};

describe.each(Object.entries(views))("tax on the %s", (_name, show) => {
  it("lists exclusive components so the lines reach the total", async () => {
    mocks.order = EXCLUSIVE;
    await show();
    const text = container.textContent;
    expect(text).toContain("CGST (9%)₹90.00SGST (9%)₹90.00");
    expect(text).toContain("Subtotal₹1,000.00");
    expect(text).toContain("−₹100.00");
    expect(text).toContain("₹1,180.00");
    expect(text).not.toContain("includes tax");
  });

  it("notes inclusive tax without adding a line", async () => {
    mocks.order = INCLUSIVE;
    await show();
    const text = container.textContent;
    expect(text).toContain("Total includes tax: VAT (18%) ₹152.54");
    expect(container.querySelector("dl")?.textContent ?? "").not.toContain("VAT");
  });

  it("uses the order's currency", async () => {
    mocks.order = { ...INCLUSIVE, currency: "EUR" };
    await show();
    expect(container.textContent).toContain("VAT (18%) €152.54");
  });

  it("keeps a taxed summary in one currency", async () => {
    mocks.order = { ...EXCLUSIVE, currency: "EUR" };
    await show();
    // The pay step's card and the detail page's totals list.
    const summary =
      container.querySelector("dl")?.closest("div.border")?.textContent ??
      container.querySelector("dl")!.textContent;
    expect(summary).toContain("€1,180.00");
    expect(summary).not.toContain("₹");
  });

  it("says nothing about tax on an untaxed order", async () => {
    mocks.order = BASE;
    await show();
    expect(container.textContent).not.toMatch(/tax|GST|VAT/i);
  });
});

// The sidebar and the real PaymentLauncher on one screen.
describe.each([
  [
    "exclusive tax",
    EXCLUSIVE,
    "Subtotal (2 items)₹1,000.00Courier delivery₹100.00Coupon discount−₹100.00" +
      "CGST (9%)₹90.00SGST (9%)₹90.00Confirmed Total₹1,180.00",
    "Pay ₹1,180.00",
  ],
  [
    "inclusive tax",
    INCLUSIVE,
    "Subtotal (2 items)₹1,000.00Courier delivery₹100.00Coupon discount−₹100.00" +
      "Confirmed Total₹1,000.00Total includes tax: VAT (18%) ₹152.54",
    "Pay ₹1,000.00",
  ],
  [
    "tax off",
    BASE,
    "Subtotal (2 items)₹1,000.00Courier delivery₹100.00Coupon discount−₹100.00" +
      "Confirmed Total₹1,000.00Processed",
    "Pay ₹1,000.00",
  ],
  [
    "a non-INR order",
    { ...EXCLUSIVE, currency: "USD" },
    "Subtotal (2 items)$1,000.00Courier delivery$100.00Coupon discount−$100.00" +
      "CGST (9%)$90.00SGST (9%)$90.00Confirmed Total$1,180.00",
    "Pay $1,180.00",
  ],
  [
    "an untaxed non-INR order",
    { ...BASE, currency: "USD" },
    "Confirmed Total$1,000.00",
    "Pay $1,000.00",
  ],
])("pay step with %s", (_name, order, summary, button) => {
  it("agrees between the sidebar and the pay button", async () => {
    mocks.order = order;
    await views["pay step"]();
    expect(container.querySelector("aside")!.textContent).toContain(summary);
    expect(
      container.querySelector('[data-testid="pay-button"]')!.textContent,
    ).toBe(button);
    if (order.currency === "USD") {
      expect(container.textContent).not.toContain("₹");
    }
  });
});

describe("order history", () => {
  it("lists each total in its order's currency", async () => {
    mocks.order = {
      results: [{ ...BASE, currency: "USD" }],
      total_pages: 1,
    };
    await act(async () => root.render(<OrdersListView />));
    expect(container.textContent).toContain("$1,000.00");
    expect(container.textContent).not.toContain("₹");
  });
});
