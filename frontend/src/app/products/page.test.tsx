import { isValidElement, type ReactElement, type ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api";
import RetryOnOverload from "@/components/RetryOnOverload";
import ProductsPage from "./page";

const fetchPage = vi.hoisted(() => vi.fn());
vi.mock("@/lib/products-api", () => ({ fetchProductsPage: fetchPage }));

type Element = ReactElement<Record<string, unknown>>;

function find(node: ReactNode, name: string): Element | undefined {
  if (Array.isArray(node)) {
    return node.map((child) => find(child, name)).find(Boolean);
  }
  if (!isValidElement(node)) return undefined;
  const element = node as Element;
  if (typeof element.type === "function" && element.type.name === name) {
    return element;
  }
  return find(element.props.children as ReactNode, name);
}

async function listing() {
  const page = await ProductsPage({ searchParams: Promise.resolve({}) });
  const grid = find(page, "ProductGrid")!;
  const render = grid.type as (props: unknown) => Promise<Element>;
  const retry = await render(grid.props);
  expect(retry.type).toBe(RetryOnOverload);
  return retry.props;
}

const shed = (code: string) =>
  new ApiError(503, "busy", undefined, { code }, 2000);

describe("product listing", () => {
  beforeEach(() => {
    fetchPage.mockReset();
  });

  it("waits out an overload shed and keeps nothing from it", async () => {
    fetchPage.mockImplementation(async () => {
      throw shed("overloaded");
    });
    const props = await listing();
    expect(props.overloaded).toBe(true);
    expect(props.retryAfterMs).toBe(2000);
    expect(props.keep).toBe(false);
  });

  it("does not retry any other failure", async () => {
    fetchPage.mockImplementation(async () => {
      throw shed("unavailable");
    });
    const props = await listing();
    expect(props.overloaded).toBe(false);
    expect(props.keep).toBe(false);
  });

  it("shows the server's reason when a shed leaves nothing to show", async () => {
    fetchPage.mockImplementation(async () => {
      throw shed("overloaded");
    });
    const props = await listing();
    const failed = props.children as Element;
    expect(failed.props.message).toBe("busy");
  });

  it("keeps a page that loaded", async () => {
    fetchPage.mockResolvedValue({
      count: 0,
      results: [],
      current_page: 1,
      total_pages: 1,
    });
    const props = await listing();
    expect(props.overloaded).toBe(false);
    expect(props.keep).toBe(true);
  });
});
