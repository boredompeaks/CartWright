// @vitest-environment jsdom
import { act, Suspense, use, useState } from "react";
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
const shown = () => container.firstElementChild!.lastElementChild!.textContent;
const status = () => container.querySelector('[role="status"]')!.textContent;

describe("RetryOnOverload", () => {
  it("holds the previous results, retries once after Retry-After plus jitter", async () => {
    await answer({ key: "search=oud", shed: false, text: "oud results" });
    await answer({ key: "search=rose", shed: true, text: "busy" });
    expect(shown()).toBe("oud results");
    const region = container.firstElementChild!;
    const results = () => region.lastElementChild!;
    expect(results().hasAttribute("inert")).toBe(true);
    expect(region.getAttribute("aria-busy")).toBe("true");
    expect(region.hasAttribute("inert")).toBe(false);
    expect(status()).toBe("Updating results…");

    await pass(2249);
    expect(refresh).not.toHaveBeenCalled();
    await pass(1);
    expect(refresh).toHaveBeenCalledTimes(1);

    await answer({ key: "search=rose", shed: false, text: "rose results" });
    expect(shown()).toBe("rose results");
    expect(results().hasAttribute("inert")).toBe(false);
    expect(status()).toBe("");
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

  it("retries a query again after it has been answered in between", async () => {
    await answer({ key: "search=rose", shed: true, text: "busy" });
    await pass(2250);
    await answer({ key: "search=rose", shed: false, text: "rose results" });
    await answer({ key: "search=rose", shed: true, text: "busy" });
    expect(shown()).toBe("rose results");
    await pass(2250);
    expect(refresh).toHaveBeenCalledTimes(2);
  });

  it("does not refresh while a navigation is in flight", async () => {
    const marker = document.body.appendChild(document.createElement("span"));
    marker.setAttribute("data-pending", "");
    await answer({ key: "search=rose", shed: true, text: "busy" });
    await pass(4500);
    expect(refresh).not.toHaveBeenCalled();
    marker.remove();
    await pass(2250);
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("keeps waiting until the retried answer arrives", async () => {
    const pending = new Promise<never>(() => {});
    let load = () => {};
    function Slow() {
      use(pending);
      return null;
    }
    function Page() {
      const [loading, setLoading] = useState(false);
      load = () => setLoading(true);
      return (
        <Suspense fallback="fallback">
          <RetryOnOverload
            queryKey="search=rose"
            overloaded
            retryAfterMs={2000}
            keep={false}
            placeholder="loading"
          >
            busy
          </RetryOnOverload>
          {loading && <Slow />}
        </Suspense>
      );
    }
    refresh.mockImplementation(() => load());
    await act(async () => root.render(<Page />));
    await pass(2250);
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(container.textContent).toBe("loading");
  });
});
