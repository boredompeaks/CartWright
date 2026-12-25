// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import PaginationNav from "./PaginationNav";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT =
  true;

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

beforeEach(() => {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

const show = (page: number) =>
  act(async () =>
    root.render(
      <>
        <PaginationNav page={page}>
          {[1, 2].map((entry) =>
            entry === page ? (
              <span key={entry} aria-current="page" tabIndex={-1}>
                {entry}
              </span>
            ) : (
              <a key={entry} href={`#${entry}`}>
                {entry}
              </a>
            ),
          )}
        </PaginationNav>
        <button>elsewhere</button>
      </>,
    ),
  );

describe("PaginationNav", () => {
  it("moves focus to the new current page when the focused link goes", async () => {
    await show(1);
    await act(async () => container.querySelector("a")!.focus());
    const focus = vi.spyOn(HTMLElement.prototype, "focus");
    await show(2);
    // Focusing must not undo the navigation's scroll to the top.
    expect(focus).toHaveBeenCalledWith({ preventScroll: true });
    focus.mockRestore();
    expect(document.activeElement?.textContent).toBe("2");
    expect(document.activeElement?.getAttribute("aria-current")).toBe("page");
  });

  it("leaves focus alone once it has moved elsewhere", async () => {
    await show(1);
    await act(async () => container.querySelector("a")!.focus());
    const button = container.querySelector("button")!;
    await act(async () => button.focus());
    await act(async () => button.blur());
    await show(2);
    expect(document.activeElement).toBe(document.body);
  });
});
