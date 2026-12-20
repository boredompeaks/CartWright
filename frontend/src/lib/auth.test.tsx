// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api";
import * as tokens from "@/lib/tokens";
import { AuthProvider, useAuth } from "./auth";

/**
 * The sign-out outcome is what the UI closes on: a shed call must keep the
 * local session and report failure, never a silent half-logout (PR364-r5).
 */

const mocks = vi.hoisted(() => ({ apiFetch: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, apiFetch: mocks.apiFetch };
});

type Auth = ReturnType<typeof useAuth>;
let captured: Auth;
function Probe() {
  captured = useAuth();
  return null;
}

// Decodes to user_id 7 through the real decodeJwtUserId.
const BOOT_TOKEN = `h.${btoa(JSON.stringify({ user_id: 7 }))}.s`;

const overload = () =>
  new ApiError(503, "Overloaded", undefined, { code: "overloaded" });

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

beforeEach(async () => {
  vi.clearAllMocks();
  localStorage.clear();
  tokens.clearTokens();
  // Boot refresh: a hinted session gets its access token back.
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(JSON.stringify({ access: BOOT_TOKEN }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
    ),
  );
  localStorage.setItem("aurel.session", "1");
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root.render(
      <AuthProvider>
        <Probe />
      </AuthProvider>,
    );
  });
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("logout outcome (PR364-r5)", () => {
  it("keeps the session and reports failure when both sign-out attempts are shed", async () => {
    vi.useFakeTimers();
    mocks.apiFetch.mockRejectedValue(overload());

    let result: boolean | undefined;
    await act(async () => {
      const pending = captured.logout();
      await vi.advanceTimersByTimeAsync(2000);
      result = await pending;
    });

    expect(mocks.apiFetch).toHaveBeenCalledTimes(2);
    expect(result).toBe(false);
    expect(tokens.getAccessToken()).toBe(BOOT_TOKEN);
    expect(tokens.hasSessionHint()).toBe(true);
    expect(captured.status).toBe("authenticated");
  });

  it("clears the session once the server confirms sign-out", async () => {
    mocks.apiFetch.mockResolvedValue(new Response(null, { status: 204 }));

    let result: boolean | undefined;
    await act(async () => {
      result = await captured.logout();
    });

    expect(result).toBe(true);
    expect(tokens.getAccessToken()).toBeNull();
    expect(tokens.hasSessionHint()).toBe(false);
    expect(captured.status).toBe("anonymous");
  });

  it("clears the session on a definitive rejection (401), not on a shed", async () => {
    mocks.apiFetch.mockRejectedValue(new ApiError(401, "Unauthorized"));

    let result: boolean | undefined;
    await act(async () => {
      result = await captured.logout();
    });

    expect(result).toBe(true);
    expect(tokens.getAccessToken()).toBeNull();
    expect(captured.status).toBe("anonymous");
  });
});

describe("logout only finishes on a definitive rejection (PR364-r6)", () => {
  it.each([
    ["a server error", new ApiError(500, "Server error")],
    ["a bad gateway", new ApiError(502, "Bad gateway")],
    ["a rate limit", new ApiError(429, "Too many requests")],
    ["a network failure", new TypeError("Failed to fetch")],
  ])("keeps the session and reports failure on %s", async (_label, err) => {
    mocks.apiFetch.mockRejectedValue(err);

    let result: boolean | undefined;
    await act(async () => {
      result = await captured.logout();
    });

    expect(result).toBe(false);
    expect(tokens.getAccessToken()).toBe(BOOT_TOKEN);
    expect(tokens.hasSessionHint()).toBe(true);
    expect(captured.status).toBe("authenticated");
  });
});
