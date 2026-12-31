// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api";
import {
  loadAttempt,
  markPaymentOpened,
  saveAttempt,
  setGuestToken,
} from "@/lib/guest-token";
import { templateConfig } from "@/lib/template.config";
import CheckoutView from "./CheckoutView";

/** Guest checkout: what the anonymous shopper sees and what gets sent. */

const mocks = vi.hoisted(() => ({
  checkout: vi.fn(),
  fetchCodQuote: vi.fn(),
  fetchGuestOrder: vi.fn(),
  replace: vi.fn(),
  launcher: vi.fn(),
  apiFetch: vi.fn(),
  items: [] as unknown[],
  cartCoupon: null as string | null,
}));

vi.mock("@/lib/api", async (original) => ({
  ...(await original<typeof import("@/lib/api")>()),
  apiFetch: mocks.apiFetch,
}));
vi.mock("@/lib/orders-api", () => ({
  checkout: mocks.checkout,
  fetchCodQuote: mocks.fetchCodQuote,
  fetchGuestOrder: mocks.fetchGuestOrder,
}));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ status: "anonymous" }) }));
vi.mock("@/lib/use-cart", () => ({
  useCart: () => ({
    data: { id: 1, items: mocks.items, coupon_code: mocks.cartCoupon },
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
vi.mock("./AddressForm", () => ({
  default: ({
    onSubmit,
    onDestinationBlur,
  }: {
    onSubmit: (d: unknown) => void;
    onDestinationBlur: (d: unknown) => void;
  }) => (
    <button
      data-testid="continue-details"
      onClick={() => {
        onDestinationBlur(DETAILS);
        onSubmit(DETAILS);
      }}
    />
  ),
}));
vi.mock("../cart/CouponForm", () => ({
  default: () => <div data-testid="coupon-form" />,
}));
vi.mock("./PaymentLauncher", () => ({
  default: (props: unknown) => {
    mocks.launcher(props);
    return <div data-testid="payment-launcher" />;
  },
}));
vi.mock("../orders/GuestOrderRecovery", () => ({
  default: () => <div data-testid="guest-recovery" />,
}));
vi.mock("../ProductImage", () => ({ default: () => null }));

const LINE = {
  id: 10,
  quantity: 2,
  variant: null,
  product: { id: 5, name: "Line", price: "500.00", variants: [] },
};

function placed(overrides: Record<string, unknown> = {}) {
  const { email, ...address } = DETAILS;
  return {
    id: 7,
    order_number: "ORD-2026-000007",
    ...address,
    guest_email: email,
    guest_token: "tok-1",
    status: "pending",
    payment_status: "pending",
    payment_method: "prepaid",
    coupon: null,
    discount_amount: "0.00",
    total_amount: "1050.00",
    shipping_amount: "50.00",
    shipping_method_code: "",
    currency: "INR",
    items: [
      { id: 1, product: 5, product_name: "Line", quantity: 2, subtotal: "1000.00" },
    ],
    ...overrides,
  };
}

let container: HTMLDivElement;
let root: Root;

const q = (testid: string) =>
  container.querySelector<HTMLElement>(`[data-testid="${testid}"]`);

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function mount() {
  const client = new QueryClient();
  await act(async () => {
    root.render(
      <QueryClientProvider client={client}>
        <CheckoutView />
      </QueryClientProvider>,
    );
  });
  await flush();
}

async function click(testid: string) {
  const el = q(testid);
  if (!el) throw new Error(`no ${testid}; html=${container.innerHTML}`);
  await act(async () => {
    el.click();
  });
  await flush();
}

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  (templateConfig.featureFlags as { guestCheckout: boolean }).guestCheckout = true;
  mocks.items = [LINE];
  mocks.cartCoupon = null;
  mocks.apiFetch.mockRejectedValue(new TypeError("offline"));
  mocks.fetchCodQuote.mockResolvedValue({ total: "1050.00", currency: "INR" });
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  vi.restoreAllMocks();
  act(() => root.unmount());
  container.remove();
});

describe("guest checkout", () => {
  it("shows the flow with a sign-in link and coupon, no redirect", async () => {
    await mount();
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(q("checkout-signin")?.getAttribute("href")).toBe("/login?next=/checkout");
    await click("continue-details");
    expect(q("coupon-form")).not.toBeNull();
    expect(q("payment-method-cod")).not.toBeNull();
  });

  it("COD: sends the shown total", async () => {
    mocks.checkout.mockResolvedValue(placed({ payment_method: "cod" }));
    await mount();
    await click("continue-details");
    await click("payment-method-cod");
    await click("create-order");
    expect(mocks.checkout.mock.calls[0][0].expected_total).toBe("1050.00");
  });

  it("a resumed order can be left to change details, with the warning kept", async () => {
    setGuestToken("tok-1");
    mocks.fetchGuestOrder.mockResolvedValue(placed());
    await mount();
    await click("change-details");
    expect(q("continue-details")).not.toBeNull();
    expect(q("payment-launcher")).toBeNull();
    expect(container.textContent).toContain("is still waiting for payment");
    expect(mocks.checkout).not.toHaveBeenCalled();
  });

  it("offers no way back once a payment window opened, even after a reload", async () => {
    setGuestToken("tok-1");
    markPaymentOpened("ORD-2026-000007");
    mocks.fetchGuestOrder.mockResolvedValue(placed());
    await mount();
    expect(q("payment-launcher")).not.toBeNull();
    expect(q("change-details")).toBeNull();
  });

  it("withdraws the way back as the payment window opens", async () => {
    setGuestToken("tok-1");
    mocks.fetchGuestOrder.mockResolvedValue(placed());
    await mount();
    expect(q("change-details")).not.toBeNull();
    await act(async () => {
      mocks.launcher.mock.lastCall![0].onWindowOpen();
    });
    expect(q("change-details")).toBeNull();
  });

  it.each([
    ["holds garbage", () => sessionStorage.setItem("aurel.payment-opened", "{")],
    [
      "refuses writes",
      () =>
        vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
          throw new DOMException("full", "QuotaExceededError");
        }),
    ],
  ])("offers no way back when storage %s", async (_, breakStorage) => {
    setGuestToken("tok-1");
    mocks.fetchGuestOrder.mockResolvedValue(placed());
    breakStorage();
    await mount();
    expect(q("payment-launcher")).not.toBeNull();
    expect(q("change-details")).toBeNull();
  });

  it("offers no way back from an order just placed", async () => {
    mocks.checkout.mockResolvedValue(placed());
    await mount();
    await click("continue-details");
    await click("create-order");
    expect(q("change-details")).toBeNull();
  });

  it("flag off: replaces to the register door and paints no flow", async () => {
    (templateConfig.featureFlags as { guestCheckout: boolean }).guestCheckout = false;
    await mount();
    expect(mocks.replace).toHaveBeenCalledWith("/register?next=/checkout");
    expect(q("continue-details")).toBeNull();
  });

  it("online: sends the email, and pays as a guest", async () => {
    mocks.checkout.mockResolvedValue(placed());
    await mount();
    await click("continue-details");
    await click("create-order");
    expect(mocks.checkout.mock.calls[0][0].guest_email).toBe(DETAILS.email);
    expect(mocks.launcher.mock.lastCall?.[0]).toMatchObject({ guest: true });
    expect(q("checkout-signin")).toBeNull();
    expect(loadAttempt()).toBeNull();
  });

  it("COD: places and opens the guest order page", async () => {
    mocks.checkout.mockResolvedValue(
      placed({ payment_method: "cod", payment_status: "cod_pending" }),
    );
    await mount();
    await click("continue-details");
    await click("payment-method-cod");
    await click("create-order");
    expect(mocks.checkout.mock.calls[0][0].payment_method).toBe("cod");
    expect(mocks.replace).toHaveBeenCalledWith("/orders/guest");
  });

  it("a lost reply keeps the key through Back and a resubmit", async () => {
    mocks.checkout.mockRejectedValueOnce(new TypeError("offline"));
    mocks.checkout.mockResolvedValue(placed());
    await mount();
    await click("continue-details");
    await click("create-order");
    await act(async () => {
      [...container.querySelectorAll("button")]
        .find((b) => b.textContent === "Back")!
        .click();
    });
    await click("continue-details");
    await click("create-order");
    const keys = mocks.checkout.mock.calls.map((call) => call[1]);
    expect(keys[1]).toBe(keys[0]);
  });

  it("a lost reply then reload replays the same key and payload", async () => {
    const payload = { ...DETAILS, guest_email: DETAILS.email };
    saveAttempt({ key: "k-1", payload });
    mocks.checkout.mockResolvedValue(placed());
    mocks.items = [];
    await mount();
    await click("check-attempt");
    expect(mocks.checkout).toHaveBeenCalledWith(payload, "k-1");
    expect(q("payment-launcher")).not.toBeNull();
  });

  it.each([404, 500])(
    "a replay whose token check answers %i offers recovery, not payment",
    async (status) => {
      mocks.checkout.mockResolvedValue(placed({ guest_token: undefined }));
      mocks.fetchGuestOrder.mockRejectedValue(new ApiError(status, "Refused"));
      await mount();
      await click("continue-details");
      await click("create-order");
      expect(q("guest-recovery")).not.toBeNull();
      expect(q("payment-launcher")).toBeNull();
    },
  );

  it("reload resumes the unpaid order without placing another", async () => {
    setGuestToken("tok-1");
    mocks.fetchGuestOrder.mockResolvedValue(placed());
    await mount();
    expect(q("payment-launcher")).not.toBeNull();
    expect(mocks.checkout).not.toHaveBeenCalled();
  });

  it("does not resume an order for a different cart, but links to it", async () => {
    setGuestToken("tok-1");
    mocks.fetchGuestOrder.mockResolvedValue(placed());
    mocks.items = [{ ...LINE, quantity: 1 }];
    await mount();
    expect(q("payment-launcher")).toBeNull();
    expect(container.querySelector('a[href="/orders/guest"]')).not.toBeNull();
  });

  it("does not resume a paid order", async () => {
    setGuestToken("tok-1");
    mocks.fetchGuestOrder.mockResolvedValue(
      placed({ status: "confirmed", payment_status: "captured" }),
    );
    await mount();
    expect(q("continue-details")).not.toBeNull();
    expect(q("payment-launcher")).toBeNull();
  });

  it("an empty cart sends a guest to find the order, never to account history", async () => {
    mocks.items = [];
    await mount();
    expect(container.querySelector('a[href="/orders/guest"]')).not.toBeNull();
    expect(container.querySelector('a[href="/orders"]')).toBeNull();
  });
});

describe("the estimated total", () => {
  const total = () =>
    container.querySelector("aside")!.textContent!.match(
      /Estimated Total(₹[\d,.]+)/,
    )?.[1];
  const note = () => q("estimate-note")?.textContent ?? "";
  const options = (...amounts: [string, boolean?][]) =>
    mocks.apiFetch.mockResolvedValue({
      options: amounts.map(([amount, free = false], i) => ({
        method: `m${i}`,
        name: `M${i}`,
        amount,
        free_shipping: free,
      })),
    });
  const review = async () => {
    await mount();
    await click("continue-details");
  };

  it("adds the quoted delivery to the items, exactly", async () => {
    mocks.items = [
      { ...LINE, quantity: 3, product: { ...LINE.product, price: "0.10" } },
    ];
    options(["0.20"]);
    await review();
    expect(total()).toBe("₹0.50");
    expect(note()).not.toContain("Delivery is not included");
    expect(note()).toContain("with any tax or offer");
  });

  it.each([
    ["free delivery", () => options(["49.00", true])],
    ["pickup at no charge", () => options(["0.00"])],
    ["no delivery configured", () => options()],
  ])("adds nothing for %s", async (_, arrange) => {
    arrange();
    await review();
    expect(total()).toBe("₹1,000.00");
    expect(note()).not.toContain("Delivery is not included");
  });

  it("says delivery is missing until it is quoted", async () => {
    await review();
    expect(total()).toBe("₹1,000.00");
    expect(note()).toContain("Delivery is not included yet.");
  });

  it("says a coupon is not in the figure", async () => {
    options(["49.00"]);
    mocks.cartCoupon = "SAVE10";
    await review();
    expect(total()).toBe("₹1,049.00");
    expect(note()).toContain("Your coupon is not included");
  });

  it("shows the server's COD total alone, without adding delivery again", async () => {
    options(["49.00"]);
    mocks.fetchCodQuote.mockResolvedValue({ total: "1099.00", currency: "INR" });
    await review();
    await click("payment-method-cod");
    expect(total()).toBe("₹1,099.00");
    expect(q("estimate-note")).toBeNull();
  });
});
