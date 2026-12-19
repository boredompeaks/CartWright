// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as tokens from "@/lib/tokens";
import { AuthProvider, useAuth } from "./auth";

/**
 * A shed refresh is not a logout: after the boot probe gives up, the HttpOnly
 * cookie may still be valid, and a later silent refresh must promote the
 * provider instead of leaving it anonymous behind a live session (PR364-r6).
 */

type Auth = ReturnType<typeof useAuth>;
let captured: Auth;
function Probe() {
  captured = useAuth();
  return null;
}

// Decodes to user_id 7 through the real decodeJwtUserId.
const BOOT_TOKEN = `h.${btoa(JSON.stringify({ user_id: 7 }))}.s`;

const SHED = () =>
  new Response(null, { status: 503, headers: { "Retry-After": "1" } });
const RESTORED = () =>
  new Response(JSON.stringify({ access: BOOT_TOKEN }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;
let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  localStorage.clear();
  tokens.clearTokens();
  fetchMock = vi.fn(async () => SHED());
  vi.stubGlobal("fetch", fetchMock);
  localStorage.setItem("aurel.session", "1");
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("boot refresh recovery (PR364-r6)", () => {
  it("promotes the provider when a later refresh restores the session", async () => {
    vi.useFakeTimers();
    await act(async () => {
      root.render(
        <AuthProvider>
          <Probe />
        </AuthProvider>,
      );
    });
    // The boot probe retries once after Retry-After, then gives up.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(captured.status).toBe("anonymous");
    // The server never rejected the session, so the hint survives the probe.
    expect(tokens.hasSessionHint()).toBe(true);

    // A later silent refresh (e.g. an apiFetch 401 retry) gets a token.
    fetchMock.mockImplementation(async () => RESTORED());
    await act(async () => {
      await tokens.refreshSession();
    });

    expect(tokens.getAccessToken()).toBe(BOOT_TOKEN);
    expect(captured.status).toBe("authenticated");
    expect(captured.userId).toBe(7);
  });

  it("stays anonymous when the boot session is definitively rejected", async () => {
    vi.useFakeTimers();
    fetchMock.mockImplementation(async () => new Response(null, { status: 401 }));
    await act(async () => {
      root.render(
        <AuthProvider>
          <Probe />
        </AuthProvider>,
      );
      await vi.advanceTimersByTimeAsync(1000);
    });

    expect(captured.status).toBe("anonymous");
    expect(tokens.hasSessionHint()).toBe(false);
  });
});
