// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearGuestToken, loadAttempt, saveAttempt, setGuestToken } from "./guest-token";
import { claimIntoAccount, createPayment, verifyPayment } from "./orders-api";

/** The guest token travels only as a header, and only for guest calls. */

const fetchMock = vi.fn();

beforeEach(() => {
  sessionStorage.clear();
  fetchMock.mockReset();
  fetchMock.mockImplementation(async () => new Response("{}", { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);
  setGuestToken("tok-secret");
});

afterEach(() => vi.unstubAllGlobals());

const SIGNED = {
  order_id: 7,
  razorpay_order_id: "o",
  razorpay_payment_id: "p",
  razorpay_signature: "s",
};

describe("guest order token", () => {
  it.each([
    ["intent", () => createPayment(7, true)],
    ["verify", () => verifyPayment(SIGNED, true)],
    ["claim", () => claimIntoAccount()],
  ])("%s sends it as a header, never in the URL or body", async (_name, call) => {
    await call();
    const [url, init] = fetchMock.mock.calls[0];
    expect(init.headers["X-Guest-Order-Token"]).toBe("tok-secret");
    expect(url).not.toContain("tok-secret");
    expect(init.body ?? "").not.toContain("tok-secret");
  });

  it("is not sent for a signed-in payment", async () => {
    await createPayment(7);
    await verifyPayment(SIGNED);
    for (const [, init] of fetchMock.mock.calls) {
      expect(init.headers).not.toHaveProperty("X-Guest-Order-Token");
    }
  });

  it("logout forgets the pending attempt and its address too", () => {
    saveAttempt({ key: "k", payload: { full_name: "A" } as never });
    clearGuestToken();
    expect(loadAttempt()).toBeNull();
  });
});
