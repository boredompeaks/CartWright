import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { ApiError } from "@/lib/api";
import {
  activeFraction,
  checkoutGate,
  cheapestOption,
  estimateErrorCopy,
  newAttemptKey,
  stepFraction,
  type EstimateOption,
} from "./CheckoutView";

const here = fileURLToPath(new URL(".", import.meta.url));
const viewSource = readFileSync(join(here, "CheckoutView.tsx"), "utf8");
const addressSource = readFileSync(join(here, "AddressForm.tsx"), "utf8");

/**
 * Flag off keeps the pre-guest sign-in wall; flag on defers to the server and
 * the client mints nothing either way.
 */
describe("guest wall flag gate", () => {
  it("walls an anonymous visitor when guestCheckout is off", () => {
    expect(checkoutGate("anonymous", false)).toBe("wall");
  });

  it("lets an anonymous visitor reach review when guestCheckout is on", () => {
    // The 403 happens at submit; the gate never pre-judges.
    expect(checkoutGate("anonymous", true)).toBe("flow");
  });

  it("never walls a signed-in customer, with the flag on or off", () => {
    expect(checkoutGate("authenticated", false)).toBe("flow");
    expect(checkoutGate("authenticated", true)).toBe("flow");
  });

  it("holds the boot state regardless of the flag", () => {
    expect(checkoutGate("loading", false)).toBe("loading");
    expect(checkoutGate("loading", true)).toBe("loading");
  });
});

/** Fill = stepsCompleted / 2: 0, 0.5, 1. */
describe("step indicator fraction", () => {
  it("is empty on Delivery, half on Review, full on Payment", () => {
    expect(stepFraction("details")).toBe(0);
    expect(stepFraction("review")).toBe(0.5);
    expect(stepFraction("pay")).toBe(1);
  });
});

/** A 400 keeps the backend's message; transport errors get local copy. */
describe("delivery estimate error copy", () => {
  it("keeps the backend's 400 message verbatim behind the spec line", () => {
    const server =
      "Shipping is not available for this destination. Please check your delivery address.";
    expect(estimateErrorCopy(new ApiError(400, server))).toBe(
      `We cannot deliver there yet. ${server}`,
    );
  });

  it("renders any other ApiError exactly as the server said it", () => {
    expect(estimateErrorCopy(new ApiError(503, "Service unavailable"))).toBe(
      "Service unavailable",
    );
  });

  it("uses local copy only when the request never reached the server", () => {
    expect(estimateErrorCopy(new TypeError("fetch failed"))).toBe(
      "We could not fetch delivery options. Check your connection and try again.",
    );
  });
});

/** 5.4: cheapest option preselected from server quotes. */
describe("cheapest option selection", () => {
  const standard: EstimateOption = {
    method: "standard",
    name: "Standard",
    amount: "70.00",
    free_shipping: false,
  };
  const express: EstimateOption = {
    method: "express",
    name: "Express",
    amount: "150.00",
    free_shipping: false,
  };
  const free: EstimateOption = {
    method: "free",
    name: "Free shipping",
    amount: "0.00",
    free_shipping: true,
  };

  it("preselects the lowest server-quoted amount", () => {
    expect(cheapestOption([express, standard, free])?.method).toBe("free");
    expect(cheapestOption([express, standard])?.method).toBe("standard");
  });

  it("answers nothing for an empty quote list", () => {
    expect(cheapestOption([])).toBeNull();
  });
});

/** One key per attempt, stable across retries; server cap is 128 chars. */
describe("order-attempt idempotency key", () => {
  it("stays within the backend's 128-character cap and differs per attempt", () => {
    const first = newAttemptKey();
    const second = newAttemptKey();
    expect(first.length).toBeLessThanOrEqual(128);
    expect(first.length).toBeGreaterThan(0);
    expect(second).not.toBe(first);
  });
});

/** Source-level pins for behaviours a refactor must not drop. */
describe("checkout preservation pins (5.4)", () => {
  it("keeps the sign-in and order hooks by testid", () => {
    for (const id of [
      "checkout-signin",
      "create-order",
      "delivery-estimate",
    ]) {
      expect(viewSource).toContain(`data-testid="${id}"`);
    }
  });

  it("mints and stores no credential in the view", () => {
    // Storage is lib/guest-token's job; the view never touches it directly.
    expect(viewSource).not.toContain("localStorage");
    expect(viewSource).not.toContain("sessionStorage");
    expect(viewSource).not.toContain("btoa(");
  });

  it("names the step motion with the progress-intent tokens only", () => {
    expect(viewSource).toContain(
      "transform var(--motion-progress-dur) var(--motion-ease)",
    );
    // No raw millisecond literal anywhere in the page's motion.
    expect(viewSource).not.toMatch(/\b\d+ms\b/);
  });

  it("keeps the PII disclosure block intact in AddressForm", () => {
    expect(addressSource).toContain(
      "Prefilled from details saved on this device.",
    );
    expect(addressSource).toContain("Forget saved details");
    expect(addressSource).toContain('data-testid="pii-disclosure"');
    expect(addressSource).toContain('data-testid="forget-saved-details"');
    expect(addressSource).toContain('data-testid="address-submit"');
  });

  it("keeps the load-bearing 404 copy on the create-order path", () => {
    expect(viewSource).toContain(
      "Your cart session expired. Please add items again.",
    );
  });
});

/**
 * The owner reversed the unconditional register redirect (guest checkout is
 * required for v1): it now applies only with the flag off. Rendered behaviour
 * is covered in CheckoutGuest.test.tsx.
 */
/**
 * Both auth doors take ?next= through safeNext; the cart's sign-in escape
 * carries the same target.
 */
describe("the next=/checkout chain (D2, U-W10-T2)", () => {
  const read = (rel: string) => readFileSync(join(here, rel), "utf8");
  const registerPage = read(join("../../app/register", "page.tsx"));
  const loginPage = read(join("../../app/login", "page.tsx"));
  const loginForm = read(join("../auth", "LoginForm.tsx"));
  const cartSource = read(join("../cart", "CartView.tsx"));

  it("/register takes ?next= through safeNext into GuestOnly", () => {
    expect(registerPage).toContain("safeNext(");
    expect(registerPage).toContain("next={next}");
    expect(registerPage).toContain("<RegisterForm />");
  });

  it("/login still takes ?next= and pushes it after a successful sign-in", () => {
    expect(loginPage).toContain("safeNext(");
    expect(loginPage).toContain("next={next}");
    expect(loginForm).toContain('router.push(next ?? "/")');
  });

  it("the cart's sign-in escape still carries the checkout target", () => {
    expect(cartSource).toContain('href="/login?next=/checkout"');
  });
});

/**
 * Pins the checkout restyle's load-bearing halves: active-third fill,
 * open-hairline fields using the shared control-boundary style, and the
 * eyebrow/heading pairs.
 */
describe("D1 checkout screen restyle (U-W12-T8)", () => {
  it("fills the rule from the active tab's fraction, derived from stepFraction", () => {
    expect(activeFraction("details")).toBeCloseTo(1 / 3, 10);
    expect(activeFraction("review")).toBeCloseTo(2 / 3, 10);
    expect(activeFraction("pay")).toBe(1);
    // That fraction is what scaleX is fed, so this pin drives the pixels.
    expect(viewSource).toContain("scaleX(${activeFraction(step)})");
    // The 5.4 arithmetic itself is untouched: 0 / 0.5 / 1 still.
    expect(stepFraction("details")).toBe(0);
    expect(stepFraction("review")).toBe(0.5);
    expect(stepFraction("pay")).toBe(1);
  });

  it("keeps the address fields open-hairline in the control-boundary token", () => {
    // Bottom rule only, using the shared control-boundary style, never inputClass.
    expect(addressSource).toContain("border-b border-field-border");
    expect(addressSource).toContain("bg-transparent");
    expect(addressSource).not.toContain(
      "border border-field-border bg-surface",
    );
    expect(addressSource).not.toContain("inputClass");
    // Label above the field, in the tracked eyebrow step.
    expect(addressSource).toContain(
      'className="mb-1 block text-eyebrow text-bronze"',
    );
  });

  it("pairs each screen eyebrow with the focused step heading", () => {
    for (const [eyebrow, heading] of [
      ["Lieu de Réception", "Carriage Destination"],
      ["Inventaire Raisonné", "Order Verification"],
      ["Règlement Scellé", "Payment Authorization"],
    ]) {
      expect(viewSource).toContain(
        `<p className="text-eyebrow text-bronze">${eyebrow}</p>`,
      );
      expect(viewSource).toContain(`\n              ${heading}\n`);
    }
    // The summary rail names the real processor.
    expect(viewSource).toContain("Processed securely via Razorpay.");
    expect(viewSource).not.toContain("Stripe");
  });
});
