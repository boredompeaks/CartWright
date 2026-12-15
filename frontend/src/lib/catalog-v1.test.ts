import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import sitemap from "@/app/sitemap";
import { API_BASE } from "./config";
import { fetchProduct, fetchProductsPage } from "./products-api";
import { getContactSettings } from "./server-settings";

/**
 * PR3a cutover pins (#79): catalog + settings callers target the v1 twins
 * exactly (legacy products/settings paths -> v1 store products/config),
 * with handling unchanged. Restock and return-window calls are pinned
 * exactly in restock.test.ts / policies.test.ts.
 */

const srcDir = fileURLToPath(new URL("..", import.meta.url));

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

type FetchReply = (input: unknown, init?: RequestInit) => Promise<Response>;

function stubFetch(reply: FetchReply) {
  const fetchMock = vi.fn(reply);
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("catalog v1 paths", () => {
  it("fetchProductsPage GETs the exact v1 list path with the 60s cache", async () => {
    const fetchMock = stubFetch(async () =>
      jsonResponse({ count: 0, total_pages: 1, results: [] }),
    );

    await fetchProductsPage(new URLSearchParams({ page: "2" }));

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toBe(`${API_BASE}/api/v1/store/products/?page=2`);
    expect(init?.method).toBe("GET");
    expect((init as RequestInit & { next?: unknown })?.next).toEqual({
      revalidate: 60,
    });
  });

  it("fetchProduct GETs the exact v1 detail path", async () => {
    const fetchMock = stubFetch(async () => jsonResponse({ slug: "oud-royale" }));

    await fetchProduct("oud-royale");

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toBe(`${API_BASE}/api/v1/store/products/oud-royale/`);
    expect((init as RequestInit & { next?: unknown })?.next).toEqual({
      revalidate: 60,
    });
  });

  it("sitemap walks the exact v1 list path", async () => {
    const fetchMock = stubFetch(async () =>
      jsonResponse({
        count: 1,
        total_pages: 1,
        results: [{ slug: "oud-royale", created_at: "2026-01-01T00:00:00Z" }],
      }),
    );

    const routes = await sitemap();

    expect(String(fetchMock.mock.calls[0][0])).toBe(
      `${API_BASE}/api/v1/store/products/?page=1`,
    );
    expect(routes.some((r) => r.url.endsWith("/products/oud-royale"))).toBe(true);
  });
});

describe("settings v1 path", () => {
  it("getContactSettings GETs the exact v1 config path and maps fields", async () => {
    let seenUrl = "";
    let seenInit: RequestInit | undefined;
    stubFetch(async (input, init) => {
      seenUrl = String(input);
      seenInit = init;
      return jsonResponse({
        support_email: "help@example.com",
        support_phone: "+1 555 0100",
        whatsapp_number: "15550100",
        whatsapp_message: "hi",
        instagram_url: "https://example.invalid/ig",
      });
    });

    await expect(getContactSettings()).resolves.toEqual({
      supportEmail: "help@example.com",
      supportPhone: "+1 555 0100",
      whatsappNumber: "15550100",
      whatsappMessage: "hi",
      instagramUrl: "https://example.invalid/ig",
    });
    expect(seenUrl).toBe(`${API_BASE}/api/v1/store/config/`);
    expect(seenInit?.next).toEqual({ revalidate: 60 });
  });
});

describe("no legacy literal remains in catalog/settings runtime files", () => {
  const expected: Array<[string, string[]]> = [
    [
      "lib/products-api.ts",
      [
        "/api/v1/store/products/?",
        "/api/v1/store/products/${slug}/",
        "/api/v1/store/products/${slug}/restock-notifications/",
      ],
    ],
    ["lib/policies.ts", ["/api/v1/store/config/"]],
    ["lib/server-settings.ts", ["/api/v1/store/config/"]],
    ["app/sitemap.ts", ["/api/v1/store/products/?page="]],
  ];

  for (const [rel, needles] of expected) {
    it(`${rel} carries only v1 api paths`, () => {
      const source = readFileSync(join(srcDir, rel), "utf8");
      // Built by join so this pin does not itself contain the banned prefix.
      const legacyApi = new RegExp(["/", "api/", "(?!v1/)"].join(""));
      expect(source).not.toMatch(legacyApi);
      for (const needle of needles) expect(source).toContain(needle);
    });
  }
});
