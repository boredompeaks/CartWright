// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import Header from "./Header";

/**
 * Header sign out is asynchronous too: the button may only settle once the
 * server confirmed the session is gone, and a shed logout must say so instead
 * of looking like a completed sign-out (PR364-r6).
 */

const mocks = vi.hoisted(() => ({ logout: vi.fn() }));

vi.mock("@/lib/auth", () => ({
  useAuth: () => ({
    status: "authenticated",
    userId: 7,
    login: vi.fn(),
    logout: mocks.logout,
  }),
}));

vi.mock("next/navigation", () => ({ usePathname: () => "/" }));

vi.mock("@/lib/use-cart", () => ({ useCart: () => ({ data: null }) }));
vi.mock("@/lib/cart-api", () => ({ cartCount: () => 0 }));

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

async function render() {
  await act(async () => {
    root.render(<Header />);
  });
}

function signOutButton(): HTMLButtonElement {
  const button = [...container.querySelectorAll("button")].find((b) =>
    /sign(ing)? out/i.test(b.textContent ?? ""),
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

describe("Header sign out (PR364-r6)", () => {
  it("stays enabled with a retry notice when sign-out could not be confirmed", async () => {
    mocks.logout.mockResolvedValue(false);
    await render();

    await act(async () => {
      signOutButton().click();
      await Promise.resolve();
    });

    expect(signOutButton().disabled).toBe(false);
    expect(signOutButton().textContent).toMatch(/sign out/i);
    expect(container.querySelector('[role="alert"]')?.textContent).toContain(
      "Still signed in",
    );
  });

  it("disables the button while sign-out is pending", async () => {
    let settle: (signedOut: boolean) => void = () => {};
    mocks.logout.mockReturnValue(
      new Promise<boolean>((resolve) => {
        settle = resolve;
      }),
    );
    await render();

    await act(async () => {
      signOutButton().click();
      await Promise.resolve();
    });

    expect(signOutButton().disabled).toBe(true);
    expect(signOutButton().textContent).toContain("Signing out");

    await act(async () => {
      settle(false);
      await Promise.resolve();
    });
    expect(signOutButton().disabled).toBe(false);
  });

  it("shows no notice once sign-out is confirmed", async () => {
    mocks.logout.mockResolvedValue(true);
    await render();

    await act(async () => {
      signOutButton().click();
      await Promise.resolve();
    });

    expect(container.querySelector('[role="alert"]')).toBeNull();
  });
});
