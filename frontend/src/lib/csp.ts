// task: T-20261119-006
//
// The single storefront CSP. `frontend/src/proxy.ts` is its only writer:
// next.config.mjs intentionally sets no CSP so a static headers() entry cannot
// drift from this per-request policy.
//
// The policy is ENFORCED on every document route. Next can only stamp inline
// scripts with the per-request nonce while a route renders per request, so
// frontend/src/app/layout.tsx pins `export const dynamic = "force-dynamic"`:
// a statically prerendered page would carry a build-time (or absent) nonce and
// its own bootstrap scripts would be blocked. Inline scripts rendered by app
// code (JSON-LD) read the same nonce via frontend/src/lib/nonce.ts.

export const CSP_HEADER = "Content-Security-Policy";

// Dev API on 8000, storefront on 3000 (3001 when taken): all loopback spellings
// of the same local stack. A configured origin replaces the set. Kept in sync
// with the image-optimizer list in next.config.mjs.
function apiOrigins(): string[] {
  const configured = process.env.NEXT_PUBLIC_API_BASE_URL;
  return configured
    ? [configured]
    : [
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
      ];
}

// Sentry POSTs envelopes to the DSN's ingest origin and connect-src is an
// allowlist: a missing origin drops the report silently after beforeSend. It is
// derived from the DSN so regions can differ; an unset/malformed DSN adds
// nothing.
function sentryOrigin(): string | null {
  const dsn = process.env.NEXT_PUBLIC_SENTRY_DSN;
  try {
    return dsn ? new URL(dsn).origin : null;
  } catch {
    return null;
  }
}

export function buildCsp(nonce: string): string {
  const origins = apiOrigins();
  const sentry = sentryOrigin();
  // Turbopack's Fast Refresh evaluates updated modules with eval in dev only;
  // the Next CSP guide adds 'unsafe-eval' for development and never ships it.
  const dev = process.env.NODE_ENV === "development";
  return [
    "default-src 'self'",
    // Razorpay Checkout loads its script from checkout.razorpay.com; without it
    // the SPA reports "Could not load the payment gateway" (CSP-blocked).
    `script-src 'self' 'nonce-${nonce}' https://checkout.razorpay.com${
      dev ? " 'unsafe-eval'" : ""
    }`,
    `style-src 'self' 'nonce-${nonce}'`,
    // React writes theme and carousel geometry as style attributes, which
    // cannot carry a nonce; scope the allowance to attributes, not elements.
    "style-src-attr 'unsafe-inline'",
    "font-src 'self'",
    `img-src 'self' ${origins.join(" ")} data: https://checkout.razorpay.com`,
    `connect-src 'self' ${origins.join(" ")} https://api.razorpay.com https://lumberjack.razorpay.com${
      sentry ? ` ${sentry}` : ""
    }`,
    "frame-src 'self' https://api.razorpay.com",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "upgrade-insecure-requests",
  ].join("; ");
}
