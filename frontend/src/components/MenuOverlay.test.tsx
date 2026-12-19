// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import MenuOverlay from "./MenuOverlay";

/**
 * Sign out is asynchronous: the menu may only close once the session is gone.
 * A shed logout keeps the shopper signed in, so the menu must stay open and
 * say so instead of dismissing silently (PR364-r5).
 */

const mocks = vi.hoisted(() => ({ logout: vi.fn(), onClose: vi.fn() }));

vi.mock("@/lib/auth", () => ({
  useAuth: () => ({
    status: "authenticated",
    userId: 7,
    login: vi.fn(),
    logout: mocks.logout,
  }),
}));

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

async function render() {
  await act(async () => {
    root.render(<MenuOverlay open onClose={mocks.onClose} />);
  });
}

function signOutButton(): HTMLButtonElement {
  const button = [...container.querySelectorAll("button")].find((b) =>
    /sign out/i.test(b.textContent ?? ""),
  );
  if (!(button instanceof HTMLButtonElement)) {
    throw new Error(`no sign-out button; html=${container.innerHTML}`);
  }
  return button;
}

beforeEach(async () => {
  vi.clearAllMocks();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

describe("MenuOverlay sign out (PR364-r5)", () => {
  it("stays open with a retry notice when sign-out could not be confirmed", async () => {
    mocks.logout.mockResolvedValue(false);
    await render();

    await act(async () => {
      signOutButton().click();
      await Promise.resolve();
    });

    expect(mocks.onClose).not.toHaveBeenCalled();
    expect(container.querySelector('[role="dialog"]')).not.toBeNull();
    expect(container.textContent).toContain("Still signed in");
  });

  it("closes the menu once sign-out is confirmed", async () => {
    mocks.logout.mockResolvedValue(true);
    await render();

    await act(async () => {
      signOutButton().click();
      await Promise.resolve();
    });

    expect(mocks.onClose).toHaveBeenCalledTimes(1);
  });
});
