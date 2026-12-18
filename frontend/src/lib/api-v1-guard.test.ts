import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

/**
 * #79 acceptance gate: no frontend caller targets the legacy /api/ mount.
 * Every URL-ish literal containing `/api` must spell `/api/v1/...`; a bare
 * `/api` or an `api/` path segment is an offender. Import specifiers may name
 * the api module (`@/lib/api`). Unit tests are excluded because they pin the
 * prefix's absence and must name it.
 */
const frontend = fileURLToPath(new URL("../../", import.meta.url));

const CODE = /\.(ts|tsx|js|jsx|mjs|cjs|json|jsonc)$/;

function walk(dir: string, out: string[] = []): string[] {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) walk(path, out);
    else if (CODE.test(entry.name)) out.push(path);
  }
  return out;
}

const sources = [
  ...walk(join(frontend, "src")).filter((path) => !/\.test\.(ts|tsx)$/.test(path)),
  ...walk(join(frontend, "e2e")),
  ...readdirSync(frontend, { withFileTypes: true })
    .filter(
      (entry) =>
        entry.isFile() &&
        CODE.test(entry.name) &&
        entry.name !== "package-lock.json",
    )
    .map((entry) => join(frontend, entry.name)),
];

const LITERAL = /(["'`])((?:\\[\s\S]|(?!\1)[^\\])*)\1/g;

function isImportSpecifier(source: string, index: number): boolean {
  const line = source.slice(source.lastIndexOf("\n", index) + 1, index);
  return /(?:from|import|require)\s*\(?\s*$/.test(line);
}

function legacyApiLiterals(source: string): string[] {
  const offenders: string[] = [];
  for (const match of source.matchAll(LITERAL)) {
    const value = match[2];
    if (!/(^|\/)api(\/|$)/.test(value)) continue;
    if (/\/?api\/v1(\/|$)/.test(value)) continue;
    if (isImportSpecifier(source, match.index ?? 0)) continue;
    offenders.push(value);
  }
  return offenders;
}

describe("#79 frontend cutover", () => {
  it("sweeps runtime modules, e2e specs and root config", () => {
    expect(sources).toContain(join(frontend, "src", "lib", "api.ts"));
    expect(sources).toContain(join(frontend, "e2e", "helpers.ts"));
    expect(sources).toContain(join(frontend, "next.config.mjs"));
    expect(sources).toContain(join(frontend, "playwright.config.ts"));
  });

  it("has no legacy /api caller left", () => {
    const offenders = sources.flatMap((path) =>
      legacyApiLiterals(readFileSync(path, "utf8")).map(
        (literal) => `${relative(frontend, path)}: ${literal}`,
      ),
    );
    expect(offenders).toEqual([]);
  });

  it("keeps the e2e product fixtures on the v1 store", () => {
    for (const rel of ["e2e/helpers.ts", "e2e/checkout.spec.ts"]) {
      expect(readFileSync(join(frontend, rel), "utf8"), rel).toContain(
        "/api/v1/store/products/",
      );
    }
  });

  it("flags the evasions the first sweep missed", () => {
    expect(
      legacyApiLiterals(
        'const LEGACY_ROOT = "/api";\nexport const legacyUrl = `${LEGACY_ROOT}/products/`;',
      ),
    ).toEqual(["/api"]);
    expect(legacyApiLiterals('const parts = ["/", "api/", "products/"];')).toEqual([
      "api/",
    ]);
    expect(legacyApiLiterals('const rewrite = { source: "/api/:path*" };')).toEqual([
      "/api/:path*",
    ]);
    expect(legacyApiLiterals('const base = "http://localhost:8000/api";')).toEqual([
      "http://localhost:8000/api",
    ]);
    expect(legacyApiLiterals('fetch(`${API}/api/v1/store/products/`);')).toEqual([]);
    expect(legacyApiLiterals('import { apiFetch } from "@/lib/api";')).toEqual([]);
  });
});
