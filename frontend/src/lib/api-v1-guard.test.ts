import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

/**
 * #79 acceptance gate: no frontend caller targets the legacy /api/ mount.
 * Runtime modules and the Playwright suite are swept together; unit tests are
 * excluded because they pin the absence of the prefix and must name it.
 */
const frontend = fileURLToPath(new URL("../../", import.meta.url));

function walk(dir: string, out: string[] = []): string[] {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) walk(path, out);
    else out.push(path);
  }
  return out;
}

const runtime = walk(join(frontend, "src")).filter(
  (path) => /\.(ts|tsx)$/.test(path) && !/\.test\.(ts|tsx)$/.test(path),
);
const e2e = walk(join(frontend, "e2e")).filter((path) => /\.ts$/.test(path));
const sources = [...runtime, ...e2e];

describe("#79 frontend cutover", () => {
  it("sweeps the runtime tree and the e2e suite", () => {
    expect(sources).toContain(join(frontend, "src", "lib", "api.ts"));
    expect(sources).toContain(join(frontend, "e2e", "helpers.ts"));
  });

  it("has no legacy /api caller left", () => {
    // Built by join so this pin does not itself contain the banned prefix.
    const legacyApi = new RegExp(["/", "api/", "(?!v1/)"].join(""));
    const offenders = sources.filter((path) =>
      legacyApi.test(readFileSync(path, "utf8")),
    );
    expect(offenders.map((path) => relative(frontend, path))).toEqual([]);
  });

  it("keeps the e2e product fixtures on the v1 store", () => {
    for (const rel of ["e2e/helpers.ts", "e2e/checkout.spec.ts"]) {
      expect(readFileSync(join(frontend, rel), "utf8"), rel).toContain(
        "/api/v1/store/products/",
      );
    }
  });
});
