// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import RetryOnOverload from "./RetryOnOverload";

const refresh = vi.fn();
const router = { refresh };
vi.mock("next/navigation", () => ({ useRouter: () => router }));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT =
  true;

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  refresh.mockReset();
  container = document.createElement("div");
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  vi.useRealTimers();
  vi.restoreAllMocks();
});

type Answer = { key: string; shed: boolean; text: string; after?: number };

async function answer({ key, shed, text, after = 2000 }: Answer) {
  await act(async () =>
    root.render(
      <RetryOnOverload
        queryKey={key}
        overloaded={shed}
        retryAfterMs={after}
        keep={!shed}
        placeholder="loading"
      >
        <p>{text}</p>
      </RetryOnOverload>,
    ),
  );
}

const pass = (ms: number) => act(async () => void vi.advanceTimersByTime(ms));
const shown = () => container.textContent;

describe("RetryOnOverload", () => {
  it("holds the previous results, retries once after Retry-After plus jitter", async () => {
    await answer({ key: "search=oud", shed: false, text: "oud results" });
    await answer({ key: "search=rose", shed: true, text: "busy" });
    expect(shown()).toBe("oud results");
    const region = container.firstElementChild!;
    expect(region.hasAttribute("inert")).toBe(true);
    expect(region.getAttribute("aria-busy")).toBe("true");

    await pass(2249);
    expect(refresh).not.toHaveBeenCalled();
    await pass(1);
    expect(refresh).toHaveBeenCalledTimes(1);

    await answer({ key: "search=rose", shed: false, text: "rose results" });
    expect(shown()).toBe("rose results");
    expect(region.hasAttribute("inert")).toBe(false);
  });

  it("shows the failure only when the retry is shed too, and stops there", async () => {
    await answer({ key: "search=rose", shed: true, text: "busy" });
    expect(shown()).toBe("loading");
    await pass(2250);
    await answer({ key: "search=rose", shed: true, text: "busy" });
    expect(shown()).toBe("busy");
    await pass(60_000);
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("drops the pending retry when the query changes", async () => {
    await answer({ key: "search=rose", shed: true, text: "busy" });
    await pass(2000);
    await answer({ key: "search=musk", shed: false, text: "musk results" });
    await pass(60_000);
    expect(refresh).not.toHaveBeenCalled();
  });

  it("restarts the wait for a new shed query", async () => {
    await answer({ key: "search=rose", shed: true, text: "busy" });
    await pass(2000);
    await answer({ key: "search=musk", shed: true, text: "busy" });
    await pass(2249);
    expect(refresh).not.toHaveBeenCalled();
    await pass(1);
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("drops the pending retry on unmount", async () => {
    await answer({ key: "search=rose", shed: true, text: "busy" });
    await act(async () => root.unmount());
    await pass(60_000);
    expect(refresh).not.toHaveBeenCalled();
    root = createRoot(container);
  });

  it("never waits longer than the cap", async () => {
    await answer({ key: "search=rose", shed: true, text: "busy", after: 60_000 });
    await pass(5250);
    expect(refresh).toHaveBeenCalledTimes(1);
  });
});
