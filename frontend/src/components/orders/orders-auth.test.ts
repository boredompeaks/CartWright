import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

/**
 * A refresh that was shed leaves the order query holding a 401; when the boot
 * retry recovers the session the query must run again, and it must not fire
 * while anonymous.
 */
const ordersDir = fileURLToPath(new URL(".", import.meta.url));
const read = (name: string) => readFileSync(join(ordersDir, name), "utf8");
const listView = read("OrdersListView.tsx");
const detailView = read("OrderDetailView.tsx");

describe("order views recover with the session", () => {
  it("keys the history query on the auth state and runs only when authenticated", () => {
    expect(listView).toContain('queryKey: ["orders", page, authStatus]');
    expect(listView).toContain('enabled: authStatus === "authenticated"');
  });

  it("keys the detail query on the auth state and runs only when authenticated", () => {
    expect(detailView).toContain(
      'queryKey: ["orders", "detail", orderId, authStatus]',
    );
    expect(detailView).toContain('enabled: !guest && authStatus === "authenticated"');
  });
});
