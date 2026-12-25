// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api";
import type { Order } from "@/lib/types";
import { paymentNeverOpened } from "@/lib/guest-token";
import PaymentLauncher from "./PaymentLauncher";

/**
 * A retryable confirmation failure (verify answers 503 while the provider
 * record is re-read) must resubmit the signed callback on retry — never
 * start a second payment for money already captured.
 */

const mocks = vi.hoisted(() => ({
  createPayment: vi.fn(),
  verifyPayment: vi.fn(),
  push: vi.fn(),
  razorpayHandler: null as null | ((response: {
    razorpay_order_id: string;
    razorpay_payment_id: string;
    razorpay_signature: string;
  }) => void),
}));

vi.mock("@/lib/orders-api", () => ({
  createPayment: mocks.createPayment,
  verifyPayment: mocks.verifyPayment,
}));

vi.mock("@/lib/razorpay", () => ({ loadRazorpay: vi.fn(async () => true) }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mocks.push }),
}));

vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}));

const ORDER = { id: 42, total_amount: "1000.00" } as Order;
const SIGNED = {
  razorpay_order_id: "order_1",
  razorpay_payment_id: "pay_1",
  razorpay_signature: "sig_1",
};

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

function button(testid: string): HTMLButtonElement {
  const el = container.querySelector(`[data-testid="${testid}"]`);
  if (!(el instanceof HTMLButtonElement)) {
    throw new Error(`no button ${testid}; html=${container.innerHTML}`);
  }
  return el;
}

beforeEach(() => {
  vi.clearAllMocks();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  mocks.createPayment.mockResolvedValue({
    key_id: "rzp_test",
    amount: 100000,
    currency: "INR",
    razorpay_order_id: "order_1",
  });
  class FakeRazorpay {
    constructor(options: {
      handler: typeof mocks.razorpayHandler;
    }) {
      mocks.razorpayHandler = options.handler;
    }
    open() {}
  }
  (window as unknown as { Razorpay: typeof FakeRazorpay }).Razorpay =
    FakeRazorpay;
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe("PaymentLauncher confirmation retry", () => {
  it("resubmits the signed callback after a 503 instead of paying again", async () => {
    mocks.verifyPayment
      .mockRejectedValueOnce(
        new ApiError(503, "Payment confirmation is unavailable; please retry"),
      )
      .mockResolvedValueOnce({ status: "confirmed" });

    await act(async () => {
      root.render(<PaymentLauncher order={ORDER} contact={{}} />);
    });
    await act(async () => {
      button("pay-button").click();
    });
    expect(mocks.razorpayHandler).not.toBeNull();

    // The gateway captures and hands back the signed callback; the first
    // confirmation is refused retryably.
    await act(async () => {
      mocks.razorpayHandler!(SIGNED);
    });
    expect(mocks.verifyPayment).toHaveBeenCalledTimes(1);
    expect(button("retry-payment").textContent).toContain("Retry confirmation");

    await act(async () => {
      button("retry-payment").click();
    });

    expect(mocks.verifyPayment).toHaveBeenCalledTimes(2);
    expect(mocks.verifyPayment).toHaveBeenLastCalledWith({
      ...SIGNED,
      order_id: ORDER.id,
    }, false);
    expect(mocks.createPayment).toHaveBeenCalledTimes(1);
    expect(mocks.push).toHaveBeenCalledWith("/orders/42?payment=success");
  });

  it("retries a 55P03 lock timeout, which a money path answers as a 503", async () => {
    mocks.verifyPayment
      .mockRejectedValueOnce(
        new ApiError(
          503,
          "The request timed out. Retry shortly.",
          undefined,
          { sqlstate: "55P03" },
        ),
      )
      .mockResolvedValueOnce({ status: "confirmed" });

    await act(async () => {
      root.render(<PaymentLauncher order={ORDER} contact={{}} />);
    });
    await act(async () => {
      button("pay-button").click();
    });
    await act(async () => {
      mocks.razorpayHandler!(SIGNED);
    });
    expect(container.querySelector('[data-testid="captured-dead-end"]')).toBeNull();
    // The lock-timeout branch, not the generic error branch.
    expect(container.textContent).toContain("still being confirmed");
    expect(button("retry-payment").textContent).toContain("Retry confirmation");

    await act(async () => {
      button("retry-payment").click();
    });
    expect(mocks.verifyPayment).toHaveBeenCalledTimes(2);
    expect(mocks.createPayment).toHaveBeenCalledTimes(1);
    expect(mocks.push).toHaveBeenCalledWith("/orders/42?payment=success");
  });

  it("keeps a 409 without a lock sqlstate as the captured dead end", async () => {
    mocks.verifyPayment.mockRejectedValueOnce(
      new ApiError(409, "Order cannot be fulfilled"),
    );

    await act(async () => {
      root.render(<PaymentLauncher order={ORDER} contact={{}} />);
    });
    await act(async () => {
      button("pay-button").click();
    });
    await act(async () => {
      mocks.razorpayHandler!(SIGNED);
    });
    expect(
      container.querySelector('[data-testid="captured-dead-end"]'),
    ).not.toBeNull();
  });
});

describe("PaymentLauncher for a guest", () => {
  it("pays and verifies with the token flag and lands on the guest page", async () => {
    await act(async () => {
      root.render(<PaymentLauncher order={ORDER} contact={{}} guest />);
    });
    mocks.createPayment.mockResolvedValue({ razorpay_order_id: "order_1" });
    mocks.verifyPayment.mockResolvedValue({});
    await act(async () => {
      button("pay-button").click();
    });
    await act(async () => {
      mocks.razorpayHandler!(SIGNED);
    });
    expect(mocks.createPayment).toHaveBeenCalledWith(ORDER.id, true);
    expect(mocks.verifyPayment.mock.lastCall?.[1]).toBe(true);
    expect(mocks.push).toHaveBeenCalledWith("/orders/guest?payment=success");
  });
});

describe("PaymentLauncher records that the window opened", () => {
  const order = { ...ORDER, order_number: "ORD-9" };

  it("before it opens, not in the gateway callback", async () => {
    sessionStorage.clear();
    let atOpen: boolean | null = null;
    const onWindowOpen = vi.fn();
    const Razorpay = (window as unknown as { Razorpay: { prototype: object } })
      .Razorpay;
    Object.assign(Razorpay.prototype, {
      open: () => {
        atOpen = paymentNeverOpened("ORD-9");
      },
    });
    await act(async () => {
      root.render(
        <PaymentLauncher
          order={order}
          contact={{}}
          onWindowOpen={onWindowOpen}
        />,
      );
    });
    expect(paymentNeverOpened("ORD-9")).toBe(true);
    await act(async () => {
      button("pay-button").click();
    });
    expect(atOpen).toBe(false);
    expect(onWindowOpen).toHaveBeenCalledTimes(1);
  });

  it("not when the payment session could not be started", async () => {
    sessionStorage.clear();
    mocks.createPayment.mockRejectedValue(new ApiError(503, "Unavailable"));
    await act(async () => {
      root.render(<PaymentLauncher order={order} contact={{}} />);
    });
    await act(async () => {
      button("pay-button").click();
    });
    expect(paymentNeverOpened("ORD-9")).toBe(true);
  });
});
