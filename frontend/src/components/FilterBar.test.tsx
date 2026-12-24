// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import FilterBar from "./FilterBar";

const nav = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("next/navigation", () => ({
  useRouter: () => nav,
  useSearchParams: () => new URLSearchParams(),
}));

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

beforeEach(async () => {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root.render(<FilterBar />));
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

async function type(value: string): Promise<string> {
  const input = container.querySelector<HTMLInputElement>("#product-search")!;
  const setValue = Object.getOwnPropertyDescriptor(
    HTMLInputElement.prototype,
    "value",
  )!.set!;
  await act(async () => {
    setValue.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  return input.value;
}

describe("FilterBar search length", () => {
  it("keeps a term of 100 code points whole", async () => {
    const term = "a".repeat(99) + "\u{1F339}";
    expect(await type(term)).toBe(term);
  });

  it("cuts a longer term at 100 code points", async () => {
    expect(await type("\u{1F339}".repeat(101))).toBe("\u{1F339}".repeat(100));
  });
});

describe("FilterBar pending state", () => {
  it("marks itself while the new results load", async () => {
    let arrive = () => {};
    nav.push.mockReturnValue(new Promise<void>((resolve) => (arrive = resolve)));
    const bar = container.firstElementChild!;
    vi.useFakeTimers();
    await type("oud");
    await act(async () => void vi.advanceTimersByTime(400));
    vi.useRealTimers();
    expect(bar.hasAttribute("data-pending")).toBe(true);

    await act(async () => arrive());
    expect(bar.hasAttribute("data-pending")).toBe(false);
  });
});
