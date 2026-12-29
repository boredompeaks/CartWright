// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api";
import CheckoutView from "./CheckoutView";

const mocks = vi.hoisted(() => ({
  checkout: vi.fn(),
  fetchCodQuote: vi.fn(),
  replace: vi.fn(),
  cartItems: [] as unknown[],
}));

vi.mock("@/lib/orders-api", () => ({
  checkout: mocks.checkout,
  fetchCodQuote: mocks.fetchCodQuote,
}));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ status: "authenticated" }) }));
vi.mock("@/lib/use-cart", () => ({
  useCart: () => ({
    data: { id: 1, items: mocks.cartItems, coupon_code: null },
    isPending: false,
    isError: false,
  }),
}));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: mocks.replace }),
}));
vi.mock("@/lib/shipping-store", () => ({
  loadShipping: () => null,
  saveShipping: vi.fn(),
}));

const DETAILS = {
  full_name: "Asha Rao",
  email: "asha@example.com",
  phone: "9876543210",
  address: "12 Rose Lane",
  city: "Mumbai",
  state: "Maharashtra",
  pincode: "400001",
};
const form = vi.hoisted(() => ({ address: "12 Rose Lane" }));
vi.mock("./AddressForm", () => ({
  default: ({ onSubmit }: { onSubmit: (d: unknown) => void }) => (
    <button
      data-testid="continue-details"
      onClick={() => onSubmit({ ...DETAILS, address: form.address })}
    />
  ),
}));
vi.mock("../cart/CouponForm", () => ({ default: () => null }));
vi.mock("./PaymentLauncher", () => ({
  default: () => <div data-testid="payment-launcher" />,
}));
vi.mock("../ProductImage", () => ({ default: () => null }));

const LINE = {
  id: 10,
  quantity: 2,
  variant: null,
  product: { id: 5, name: "Live Cart Line", price: "500.00", variants: [] },
};

function placed(overrides: Record<string, unknown> = {}) {
  return {
    id: 7,
    order_number: "ORD-2026-000007",
    ...DETAILS,
    status: "pending",
    payment_method: "cod",
    coupon: null,
    discount_amount: "0.00",
    total_amount: "1050.00",
    shipping_amount: "50.00",
    shipping_method_code: "",
    currency: "INR",
    items: [
      {
        id: 1,
        product_name: "Ordered Line",
        quantity: 2,
        price: "500.00",
        subtotal: "1000.00",
      },
    ],
    ...overrides,
  };
}

let container: HTMLDivElement;
let root: Root;
let client: QueryClient;

const find = (testid: string) =>
  container.querySelector<HTMLElement>(`[data-testid="${testid}"]`);

async function settle() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function click(testid: string) {
  const el = find(testid);
  if (!el) throw new Error(`no ${testid}: ${container.textContent}`);
  await act(async () => el.click());
  await settle();
}

async function toReview() {
  await act(async () =>
    root.render(
      <QueryClientProvider client={client}>
        <CheckoutView />
      </QueryClientProvider>,
    ),
  );
  await click("continue-details");
}

async function back() {
  const el = [...container.querySelectorAll("button")].find(
    (b) => b.textContent === "Back",
  )!;
  await act(async () => el.click());
}

const payload = (call: number) => mocks.checkout.mock.calls[call][0];
const key = (call: number) => mocks.checkout.mock.calls[call][1];

beforeEach(() => {
  vi.clearAllMocks();
  form.address = DETAILS.address;
  mocks.cartItems = [LINE];
  mocks.fetchCodQuote.mockResolvedValue({ total: "1050.00", currency: "INR" });
  mocks.checkout.mockImplementation(async () => {
    mocks.cartItems = [];
    return placed();
  });
  client = new QueryClient();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  client.clear();
  container.remove();
});

describe("choosing how to pay", () => {
  it("offers no choice when the server offers no COD", async () => {
    mocks.fetchCodQuote.mockResolvedValue(null);
    mocks.checkout.mockResolvedValue(placed({ payment_method: "prepaid" }));
    await toReview();
    expect(find("payment-method-cod")).toBeNull();
    expect(container.querySelector("fieldset")).toBeNull();
    expect(container.textContent).not.toMatch(/cash on delivery/i);
    await click("create-order");
    expect(payload(0)).not.toHaveProperty("payment_method");
    expect(find("payment-launcher")).not.toBeNull();
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it("states the server's total before a COD order is placed", async () => {
    await toReview();
    expect(mocks.fetchCodQuote).toHaveBeenCalledWith(
      "Maharashtra",
      "400001",
      undefined,
    );
    expect(find("cod-amount")).toBeNull();
    await click("payment-method-cod");
    expect(find("cod-amount")!.textContent).toBe(
      "You'll pay ₹1,050.00 in cash on delivery",
    );
    expect(find("create-order")!.textContent).toBe("Place order");
    expect(container.querySelector("aside")!.textContent).toContain(
      "Estimated Total₹1,050.00",
    );
    expect(mocks.checkout).not.toHaveBeenCalled();
  });
});

describe("placing a COD order", () => {
  it("goes to the order, never to payment, and refreshes the cart", async () => {
    await toReview();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    await click("payment-method-cod");
    await click("create-order");
    expect(payload(0).payment_method).toBe("cod");
    expect(mocks.replace).toHaveBeenCalledWith("/orders/7");
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["cart"] });
    expect(find("payment-launcher")).toBeNull();
    expect(find("cod-due")!.textContent).toBe(
      "₹1,050.00 is due in cash on delivery.",
    );
    const summary = container.querySelector("aside")!.textContent;
    expect(summary).toContain("Ordered Line");
    expect(summary).not.toContain("Live Cart Line");
    expect(summary).not.toContain("Razorpay");
  });

  it("sends one request for a double click", async () => {
    mocks.checkout.mockReturnValue(new Promise(() => {}));
    await toReview();
    await click("payment-method-cod");
    await click("create-order");
    await click("create-order");
    expect(mocks.checkout).toHaveBeenCalledTimes(1);
  });

  it("retries a lost reply with the same key, though the cart is empty", async () => {
    mocks.checkout.mockImplementationOnce(async () => {
      mocks.cartItems = [];
      throw new TypeError("Failed to fetch");
    });
    await toReview();
    await click("payment-method-cod");
    await click("create-order");
    await click("create-order");
    expect(key(1)).toBe(key(0));
    expect(payload(1).payment_method).toBe("cod");
    expect(mocks.replace).toHaveBeenCalledWith("/orders/7");
    expect(container.textContent).not.toContain("earlier attempt");
  });

  it("says so when changed details get the earlier order back", async () => {
    mocks.checkout.mockRejectedValueOnce(new ApiError(502, "Bad gateway"));
    await toReview();
    await click("payment-method-cod");
    await click("create-order");
    await back();
    form.address = "99 New Road";
    await click("continue-details");
    await click("create-order");
    expect(key(1)).toBe(key(0));
    expect(container.textContent).toContain("changes were not applied");
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(find("payment-launcher")).toBeNull();
  });

  it("starts a new purchase when COD follows a lost online attempt", async () => {
    mocks.checkout.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await toReview();
    await click("create-order");
    await click("payment-method-cod");
    await click("create-order");
    expect(key(1)).not.toBe(key(0));
  });

  it("lets a refused shopper pay online without retyping", async () => {
    const refusal = "Cash on delivery is not available for orders above 100.00";
    mocks.checkout
      .mockRejectedValueOnce(new ApiError(400, refusal))
      .mockResolvedValue(placed({ payment_method: "prepaid" }));
    await toReview();
    await click("payment-method-cod");
    mocks.fetchCodQuote.mockResolvedValue(null);
    await click("create-order");
    expect(container.querySelector('[role="alert"]')!.textContent).toBe(refusal);
    expect(container.textContent).toContain("isn't available for this order");
    await click("switch-to-online");
    await click("create-order");
    expect(payload(1)).not.toHaveProperty("payment_method");
    expect(payload(1).address).toBe(DETAILS.address);
    expect(find("payment-launcher")).not.toBeNull();
  });
});

describe("a total that moved after the quote", () => {
  const changed = new ApiError(409, "changed", undefined, {
    code: "total_changed",
    total: "1250.00",
    currency: "INR",
  });

  it("shows the new total and places the order only on a second confirm", async () => {
    mocks.checkout.mockRejectedValueOnce(changed);
    await toReview();
    await click("payment-method-cod");
    mocks.fetchCodQuote.mockResolvedValue({ total: "1250.00", currency: "INR" });
    await click("create-order");
    expect(payload(0).expected_total).toBe("1050.00");
    expect(container.querySelector('[role="alert"]')!.textContent).toBe(
      "The total is now ₹1,250.00. Check it and place your order again.",
    );
    expect(find("cod-amount")!.textContent).toContain("₹1,250.00");
    expect(mocks.checkout).toHaveBeenCalledTimes(1);
    await click("create-order");
    expect(payload(1).expected_total).toBe("1250.00");
    expect(payload(1).address).toBe(DETAILS.address);
    expect(mocks.replace).toHaveBeenCalledWith("/orders/7");
  });

  it("sends no total for an online order", async () => {
    mocks.checkout.mockResolvedValue(placed({ payment_method: "prepaid" }));
    await toReview();
    await click("create-order");
    expect(payload(0)).not.toHaveProperty("expected_total");
  });
});

describe("a throttled COD quote", () => {
  it("says so and offers COD again after a retry", async () => {
    mocks.fetchCodQuote.mockRejectedValueOnce(new ApiError(429, "Slow down"));
    await toReview();
    expect(find("payment-method-cod")).toBeNull();
    expect(container.textContent).toContain("couldn't check cash on delivery");
    await click("retry-cod-quote");
    expect(find("payment-method-cod")).not.toBeNull();
    expect(container.textContent).not.toContain("couldn't check");
  });
});

describe("after a placement that did not go through", () => {
  it("moves focus to the refusal", async () => {
    mocks.checkout.mockRejectedValueOnce(new ApiError(400, "Not available"));
    await toReview();
    await click("payment-method-cod");
    await click("create-order");
    expect(document.activeElement?.textContent).toBe("Not available");
  });

  it("offers no switch to online while a COD reply is missing", async () => {
    mocks.checkout.mockImplementationOnce(async () => {
      mocks.cartItems = [];
      throw new TypeError("Failed to fetch");
    });
    await toReview();
    await click("payment-method-cod");
    await click("create-order");
    expect(find("switch-to-online")).toBeNull();
    expect((find("payment-method-online") as HTMLInputElement).disabled).toBe(true);
    await click("create-order");
    expect(key(1)).toBe(key(0));
  });
});

describe("a quote that fails to refresh", () => {
  it("withdraws COD and its stale total until a retry succeeds", async () => {
    await toReview();
    await click("payment-method-cod");
    mocks.fetchCodQuote.mockRejectedValueOnce(new ApiError(429, "Slow down"));
    await act(() => client.refetchQueries({ queryKey: ["cod-quote"] }));
    await settle();
    expect(find("cod-amount")).toBeNull();
    expect((find("payment-method-cod") as HTMLInputElement).disabled).toBe(true);
    expect(find("create-order")!.textContent).toBe("Create order");
    await click("retry-cod-quote");
    expect(find("cod-amount")!.textContent).toContain("₹1,050.00");
    expect(find("create-order")!.textContent).toBe("Place order");
  });
});
