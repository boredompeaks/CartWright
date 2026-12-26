/**
 * Guest order credential in sessionStorage (tab-scoped): header-only, never a
 * URL or log, no lifecycle listeners (explicit logout is the one clear point),
 * and every accessor degrades to "no token" during SSR or when storage fails.
 */

import type { CheckoutPayload } from "./orders-api";

/** Non-secret key; the stored VALUE is the credential. */
export const GUEST_TOKEN_STORAGE_KEY = "aurel.guest-order";

export function getGuestToken(): string | null {
  try {
    if (typeof window === "undefined") return null;
    const value = window.sessionStorage.getItem(GUEST_TOKEN_STORAGE_KEY);
    return value && value.trim() !== "" ? value : null;
  } catch {
    return null;
  }
}

/** Stores the credential verbatim; blank input is never a usable token. */
export function setGuestToken(token: string): void {
  if (!token || token.trim() === "") return;
  try {
    if (typeof window === "undefined") return;
    window.sessionStorage.setItem(GUEST_TOKEN_STORAGE_KEY, token);
  } catch {
    // Storage unavailable: behave as "no token" rather than fail the caller.
  }
}

/** A guest checkout sent but not yet answered, so a reload can replay it. */
export type PendingAttempt = { key: string; payload: CheckoutPayload };

const ATTEMPT_KEY = "aurel.guest-attempt";

export function loadAttempt(): PendingAttempt | null {
  try {
    if (typeof window === "undefined") return null;
    const raw = window.sessionStorage.getItem(ATTEMPT_KEY);
    return raw ? (JSON.parse(raw) as PendingAttempt) : null;
  } catch {
    return null;
  }
}

/** `null` forgets it: the server has answered. */
export function saveAttempt(attempt: PendingAttempt | null): void {
  try {
    if (typeof window === "undefined") return;
    if (attempt) {
      window.sessionStorage.setItem(ATTEMPT_KEY, JSON.stringify(attempt));
    } else {
      window.sessionStorage.removeItem(ATTEMPT_KEY);
    }
  } catch {
    // Storage unavailable: the in-memory attempt key still covers a retry.
  }
}

const OPENED_KEY = "aurel.payment-opened";

function openedOrders(): string[] {
  const value: unknown = JSON.parse(
    window.sessionStorage.getItem(OPENED_KEY) ?? "[]",
  );
  if (!Array.isArray(value)) throw new TypeError(OPENED_KEY);
  return value as string[];
}

/** Call before the payment window opens: a redirect can skip its callback. */
export function markPaymentOpened(orderNumber: string): void {
  try {
    window.sessionStorage.setItem(
      OPENED_KEY,
      JSON.stringify([...openedOrders(), orderNumber]),
    );
  } catch {
    // `paymentNeverOpened` answers false on the same broken storage.
  }
}

/** False unless storage can prove it; the rewrite catches a refused write. */
export function paymentNeverOpened(orderNumber: string): boolean {
  try {
    const opened = openedOrders();
    window.sessionStorage.setItem(OPENED_KEY, JSON.stringify(opened));
    return !opened.includes(orderNumber);
  } catch {
    return false;
  }
}

/** Called on logout, and once the order has moved into an account. */
export function clearGuestToken(): void {
  saveAttempt(null);
  try {
    if (typeof window === "undefined") return;
    window.sessionStorage.removeItem(GUEST_TOKEN_STORAGE_KEY);
  } catch {
    // ignore — the tab's storage is going away anyway
  }
}
