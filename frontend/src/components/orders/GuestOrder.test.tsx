// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api";
import { getGuestToken, setGuestToken } from "@/lib/guest-token";
import GuestOrderView from "./GuestOrderView";

/** The guest's order page: read by token, recovered by code, claimed by account. */

const mocks = vi.hoisted(() => ({
  status: "anonymous",
  fetchGuestOrder: vi.fn(),
  requestClaimCode: vi.fn(),
  claimGuestOrder: vi.fn(),
  claimIntoAccount: vi.fn(),
  launcher: vi.fn(),
  replace: vi.fn(),
}));

vi.mock("@/lib/orders-api", () => ({
  fetchGuestOrder: mocks.fetchGuestOrder,
  fetchOrder: vi.fn(),
  requestClaimCode: mocks.requestClaimCode,
  claimGuestOrder: mocks.claimGuestOrder,
  claimIntoAccount: mocks.claimIntoAccount,
}));
vi.mock("@/lib/auth", () => ({ useAuth: () => ({ status: mocks.status }) }));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: mocks.replace }),
}));
vi.mock("@/lib/shipping-store", () => ({ loadShipping: () => null }));
vi.mock("../checkout/PaymentLauncher", () => ({
  default: (props: unknown) => {
    mocks.launcher(props);
    return null;
  },
}));
vi.mock("./ShipmentTracking", () => ({ default: () => null }));

const ORDER = {
  id: 7,
  order_number: "ORD-2026-000007",
  status: "pending",
  payment_status: "pending",
  fulfilment_status: "unfulfilled",
  total_amount: "1050.00",
  shipping_amount: "50.00",
  discount_amount: "0.00",
  tax_amount: "0.00",
  tax_inclusive: true,
  currency: "INR",
  created_at: "2026-12-25T10:00:00Z",
  items: [],
};

let container: HTMLDivElement;
let root: Root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function mount() {
  await act(async () => {
    root.render(
      <QueryClientProvider client={new QueryClient()}>
        <GuestOrderView paymentSuccess={false} />
      </QueryClientProvider>,
    );
  });
  await flush();
}

async function type(id: string, value: string) {
  const input = container.querySelector<HTMLInputElement>(`#${id}`)!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function press(text: string) {
  const button = [...container.querySelectorAll("button")].find(
    (b) => b.textContent === text,
  );
  if (!button) throw new Error(`no "${text}"; html=${container.innerHTML}`);
  await act(async () => {
    button.click();
  });
  await flush();
}

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  mocks.status = "anonymous";
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe("guest order page", () => {
  it("shows the order, resumes payment as a guest and links no account page", async () => {
    mocks.fetchGuestOrder.mockResolvedValue(ORDER);
    await mount();
    expect(container.querySelector("h1")?.textContent).toBe("Order ORD-2026-000007");
    expect(mocks.launcher.mock.lastCall?.[0]).toMatchObject({ guest: true });
    const hrefs = [...container.querySelectorAll("a")].map((a) => a.getAttribute("href"));
    expect(hrefs.filter((h) => h === "/orders" || h?.startsWith("/orders/7"))).toEqual([]);
    expect(hrefs.filter((h) => h?.startsWith("/returns"))).toEqual([]);
  });

  it("keeps the token off screen until asked and out of every link", async () => {
    setGuestToken("tok-secret");
    mocks.fetchGuestOrder.mockResolvedValue(ORDER);
    await mount();
    expect(container.textContent).not.toContain("tok-secret");
    await press("Show order token for tracking");
    expect(container.textContent).toContain("tok-secret");
    for (const a of container.querySelectorAll("a")) {
      expect(a.getAttribute("href")).not.toContain("tok-secret");
    }
  });

  it("without the token, recovers by emailed code", async () => {
    mocks.fetchGuestOrder.mockRejectedValueOnce(new ApiError(404, "Order not found"));
    mocks.fetchGuestOrder.mockResolvedValue(ORDER);
    mocks.requestClaimCode.mockResolvedValue({ message: "If that order exists, sent." });
    mocks.claimGuestOrder.mockResolvedValue(undefined);
    await mount();
    await type("recover-number", "ORD-2026-000007");
    await type("recover-email", "asha@example.com");
    await press("Email me a code");
    expect(mocks.requestClaimCode).toHaveBeenCalledWith("asha@example.com", "ORD-2026-000007");
    expect(container.textContent).toContain("If that order exists, sent.");
    expect(document.activeElement?.id).toBe("recover-code");
    container.querySelector<HTMLInputElement>("#recover-email")!.focus();
    await press("Send another code");
    expect(document.activeElement?.id).toBe("recover-code");
    await type("recover-code", "c0de");
    await press("Open my order");
    expect(mocks.claimGuestOrder).toHaveBeenCalledWith("ORD-2026-000007", "c0de");
    expect(container.querySelector("h1")?.textContent).toBe("Order ORD-2026-000007");
  });

  it("a signed-in visitor claims it, and the token is dropped", async () => {
    mocks.status = "authenticated";
    setGuestToken("tok-secret");
    mocks.fetchGuestOrder.mockResolvedValue(ORDER);
    mocks.claimIntoAccount.mockResolvedValue({ ...ORDER, id: 7 });
    await mount();
    await press("Add this order to my account");
    expect(mocks.replace).toHaveBeenCalledWith("/orders/7");
    expect(getGuestToken()).toBeNull();
  });
});
