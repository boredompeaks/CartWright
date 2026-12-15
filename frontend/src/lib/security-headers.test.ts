import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { NextRequest } from "next/server";
import { beforeEach, describe, expect, it } from "vitest";
import nextConfig from "../../next.config.mjs";

type SecurityHeader = { key: string; value: string };
type SecurityConfig = {
  poweredByHeader?: boolean;
  headers: () => Promise<{ headers: SecurityHeader[] }[]>;
};
type CspModule = {
  CSP_HEADER: string;
  buildCsp: (nonce: string) => string;
};
type ProxyModule = {
  proxy: (request: NextRequest) => Response;
  config: {
    matcher: {
      source: string;
      missing?: { type: string; key: string; value?: string }[];
    }[];
  };
};

const cspPath = fileURLToPath(new URL("./csp.ts", import.meta.url));
const proxyPath = fileURLToPath(new URL("../proxy.ts", import.meta.url));
const layoutPath = fileURLToPath(new URL("../app/layout.tsx", import.meta.url));
const appPath = fileURLToPath(new URL("../app", import.meta.url));
const ROUTES = [
  "/login",
  "/register",
  "/forgot-password",
  "/forgot-username",
  "/reset-password",
  "/verify-email",
  "/resend-verification",
  "/checkout",
  "/orders",
  "/",
  "/products",
  "/products/example",
  "/cart",
  "/contact",
  "/privacy",
  "/terms",
  "/returns",
  "/shipping",
  "/track-order",
  "/staff/login",
];
// Every cross-origin asset the storefront loads, and the directive that must
// carry it. Review this list when a dependency starts fetching a new origin.
const EXTERNAL_ASSETS = [
  {
    origin: "https://checkout.razorpay.com",
    directive: "script-src",
    consumer: "src/lib/razorpay.ts loads checkout.js",
  },
  {
    origin: "https://api.razorpay.com",
    directive: "frame-src",
    consumer: "Razorpay Checkout iframe",
  },
  {
    origin: "https://api.razorpay.com",
    directive: "connect-src",
    consumer: "Razorpay Checkout XHR",
  },
  {
    origin: "https://lumberjack.razorpay.com",
    directive: "connect-src",
    consumer: "Razorpay telemetry beacon",
  },
];

const policyOf = (response: Response, name: string): string =>
  response.headers.get(name) ?? "";
const nonceOf = (csp: string): string | undefined =>
  csp.match(/'nonce-([^']+)'/)?.[1];
const directive = (csp: string, name: string): string =>
  csp
    .split(";")
    .map((part) => part.trim())
    .find((part) => part.split(" ")[0] === name) ?? "";

async function loadCsp(): Promise<CspModule> {
  return (await import("./csp")) as unknown as CspModule;
}

async function loadProxy(): Promise<ProxyModule> {
  return (await import("../proxy")) as unknown as ProxyModule;
}

async function securityHeaders(
  config = nextConfig as unknown as SecurityConfig,
): Promise<SecurityHeader[]> {
  const [{ headers }] = await config.headers();
  return headers;
}

function headerValue(headers: SecurityHeader[], key: string): string | undefined {
  return headers.find((header) => header.key === key)?.value;
}

function filesUnder(dir: string): string[] {
  return readdirSync(dir).flatMap((entry) => {
    const path = join(dir, entry);
    return statSync(path).isDirectory()
      ? filesUnder(path)
      : path.endsWith(".tsx")
        ? [path]
        : [];
  });
}

// Next matches the request against the exported matcher before proxy() runs,
// so an exclusion added there silently drops the enforcing policy from that
// route while every proxy()-level assertion above still passes. Evaluate the
// matcher's negative lookahead exactly: "/" followed by the excluded prefixes.
function matcherExclusions(source: string): RegExp[] {
  const lookahead = source.match(/\(\?!([^)]*)\)/)?.[1];
  if (!lookahead) {
    throw new Error(`matcher source has no exclusion lookahead: ${source}`);
  }
  return lookahead.split("|").map((part) => new RegExp(`^(?:${part})`));
}

function matcherExcludes(path: string, exclusions: RegExp[]): boolean {
  const rest = path.replace(/^\//, "");
  return exclusions.some((pattern) => pattern.test(rest));
}

beforeEach(() => {
  delete process.env.NEXT_PUBLIC_SENTRY_DSN;
  delete process.env.NEXT_PUBLIC_API_BASE_URL;
});

describe("storefront CSP", () => {
  it("enforces one policy on every document route and never reports only", async () => {
    expect(existsSyncSafe(cspPath)).toBe(true);
    expect(existsSyncSafe(proxyPath)).toBe(true);
    const { proxy } = await loadProxy();

    for (const path of ROUTES) {
      const response = proxy(new NextRequest(`http://localhost:3000${path}`));
      const csp = policyOf(response, "Content-Security-Policy");
      expect(csp, path).not.toBe("");
      expect(policyOf(response, "Content-Security-Policy-Report-Only"), path).toBe(
        "",
      );
      const nonce = nonceOf(csp);
      expect(nonce, path).toBeTruthy();
      expect(directive(csp, "script-src")).toContain(`'nonce-${nonce}'`);
      expect(directive(csp, "script-src")).not.toContain("'unsafe-inline'");
      expect(directive(csp, "style-src")).toContain(`'nonce-${nonce}'`);
      expect(
        response.headers.get("x-middleware-request-content-security-policy"),
      ).toBe(csp);
      expect(response.headers.get("x-middleware-request-x-nonce")).toBe(nonce);
    }
  });

  it("keeps the directives the app needs and covers every external asset", async () => {
    const { buildCsp } = await loadCsp();
    const csp = buildCsp("test-nonce");

    expect(directive(csp, "default-src")).toBe("default-src 'self'");
    expect(directive(csp, "script-src")).toContain("'nonce-test-nonce'");
    expect(directive(csp, "script-src")).not.toContain("'unsafe-eval'");
    expect(directive(csp, "style-src")).toContain("'nonce-test-nonce'");
    expect(directive(csp, "style-src")).not.toContain("'unsafe-inline'");
    expect(directive(csp, "style-src-attr")).toContain("'unsafe-inline'");
    // next/font serves the woff2 files from the build: no font origin is
    // external, so a font CDN would have to be added deliberately.
    expect(directive(csp, "font-src")).toBe("font-src 'self'");
    expect(directive(csp, "img-src")).toContain("data:");
    expect(directive(csp, "connect-src")).toContain("http://localhost:8000");
    expect(directive(csp, "object-src")).toBe("object-src 'none'");
    expect(directive(csp, "base-uri")).toBe("base-uri 'self'");
    expect(directive(csp, "form-action")).toBe("form-action 'self'");
    expect(directive(csp, "frame-ancestors")).toBe("frame-ancestors 'none'");
    expect(directive(csp, "upgrade-insecure-requests")).toBe(
      "upgrade-insecure-requests",
    );

    for (const { origin, directive: name, consumer } of EXTERNAL_ASSETS) {
      expect(directive(csp, name), `${consumer}: ${origin}`).toContain(origin);
    }

    const saved = process.env.NEXT_PUBLIC_SENTRY_DSN;
    process.env.NEXT_PUBLIC_SENTRY_DSN =
      "https://public@o1.ingest.sentry.io/42";
    try {
      expect(directive(buildCsp("n"), "connect-src")).toContain(
        "https://o1.ingest.sentry.io",
      );
    } finally {
      if (saved === undefined) {
        delete process.env.NEXT_PUBLIC_SENTRY_DSN;
      } else {
        process.env.NEXT_PUBLIC_SENTRY_DSN = saved;
      }
    }

    const configured = process.env.NEXT_PUBLIC_API_BASE_URL;
    process.env.NEXT_PUBLIC_API_BASE_URL = "https://api.example.test";
    try {
      expect(directive(buildCsp("n"), "connect-src")).toContain(
        "https://api.example.test",
      );
      expect(directive(buildCsp("n"), "img-src")).toContain(
        "https://api.example.test",
      );
    } finally {
      if (configured === undefined) {
        delete process.env.NEXT_PUBLIC_API_BASE_URL;
      } else {
        process.env.NEXT_PUBLIC_API_BASE_URL = configured;
      }
    }
  });

  it("allows eval only in development, where Fast Refresh needs it", async () => {
    const { buildCsp } = await loadCsp();
    expect(directive(buildCsp("n"), "script-src")).not.toContain("'unsafe-eval'");

    const env = process.env as Record<string, string | undefined>;
    const saved = env.NODE_ENV;
    env.NODE_ENV = "development";
    try {
      expect(directive(buildCsp("n"), "script-src")).toContain("'unsafe-eval'");
    } finally {
      env.NODE_ENV = saved;
    }
  });

  it("renders every route per request so the nonce is never stale", () => {
    const layout = readFileSync(layoutPath, "utf8");
    expect(layout).toContain('export const dynamic = "force-dynamic"');
  });

  it("nonces every inline script the app renders itself", () => {
    for (const file of filesUnder(appPath)) {
      const source = readFileSync(file, "utf8");
      for (const match of source.matchAll(/<script\b[\s\S]*?>/gi)) {
        expect(match[0], `${file}: ${match[0]}`).toContain("nonce=");
      }
    }
  });

  it("mints a fresh nonce per request and mirrors it in the policy", async () => {
    const { proxy } = await loadProxy();
    const first = proxy(new NextRequest("http://localhost:3000/login"));
    const second = proxy(new NextRequest("http://localhost:3000/login"));
    const firstCsp = policyOf(first, "Content-Security-Policy");
    const secondCsp = policyOf(second, "Content-Security-Policy");
    const firstNonce = nonceOf(firstCsp);
    const secondNonce = nonceOf(secondCsp);

    expect(firstNonce).toBeTruthy();
    expect(secondNonce).toBeTruthy();
    expect(firstNonce).not.toBe(secondNonce);
    expect(directive(firstCsp, "script-src")).toContain(
      `'nonce-${firstNonce}'`,
    );
    expect(directive(firstCsp, "style-src")).toContain(`'nonce-${firstNonce}'`);
    expect(
      first.headers.get("x-middleware-request-content-security-policy"),
    ).toBe(firstCsp);
  });

  // task: PR323-delta1
  it("admits every document route through the proxy matcher", async () => {
    const { proxy, config } = await loadProxy();
    expect(config.matcher).toEqual([
      {
        source: "/((?!api|_next/static|_next/image|favicon.ico|.*\\.[^/]+$).*)",
        missing: [
          { type: "header", key: "next-router-prefetch" },
          { type: "header", key: "purpose", value: "prefetch" },
        ],
      },
    ]);

    const exclusions = matcherExclusions(config.matcher[0].source);
    for (const path of ROUTES) {
      expect(matcherExcludes(path, exclusions), path).toBe(false);
    }
    for (const path of [
      "/api/orders/",
      "/_next/static/chunks/main.js",
      "/_next/image",
      "/favicon.ico",
      "/robots.txt",
    ]) {
      expect(matcherExcludes(path, exclusions), path).toBe(true);
    }

    for (const path of ["/checkout", "/products/example"]) {
      const response = proxy(new NextRequest(`http://localhost:3000${path}`));
      expect(policyOf(response, "Content-Security-Policy"), path).not.toBe("");
    }
  });

  it("leaves CSP to the proxy and keeps every other header enforced", async () => {
    const headers = await securityHeaders();
    expect(headerValue(headers, "Content-Security-Policy")).toBeUndefined();
    expect(
      headerValue(headers, "Content-Security-Policy-Report-Only"),
    ).toBeUndefined();
    expect(headerValue(headers, "X-Content-Type-Options")).toBe("nosniff");
    expect(headerValue(headers, "X-Frame-Options")).toBe("DENY");
    expect(headerValue(headers, "Referrer-Policy")).toBe(
      "strict-origin-when-cross-origin",
    );
    expect(headerValue(headers, "Permissions-Policy")).toBe(
      "camera=(), microphone=(), geolocation=()",
    );
    expect(headerValue(headers, "Cross-Origin-Opener-Policy")).toBe(
      "same-origin-allow-popups",
    );
    expect(headerValue(headers, "Cross-Origin-Resource-Policy")).toBe(
      "same-origin",
    );
    expect(headerValue(headers, "Cross-Origin-Embedder-Policy")).toBeUndefined();
    expect(nextConfig.poweredByHeader).toBe(false);
  });
});

function existsSyncSafe(path: string): boolean {
  try {
    return statSync(path).isFile();
  } catch {
    return false;
  }
}
