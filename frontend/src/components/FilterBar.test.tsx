// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import FilterBar from "./FilterBar";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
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
