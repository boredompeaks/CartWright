import { API_BASE } from "./config";
import { getAccessToken, refreshSession } from "./tokens";

export type FieldErrors = Record<string, string[]>;

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public fieldErrors?: FieldErrors,
    public extras?: Record<string, unknown>,
    /** The server's Retry-After, when it sent one. */
    public retryAfterMs?: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

type Opts = {
  method?: string;
  body?: unknown;
  /** Attach the JWT and enable silent-refresh-on-401. */
  auth?: boolean;
  /** Next server-fetch caching (ISR) for server-component data calls. */
  revalidate?: number;
  /**
   * Merged before the built-ins, so callers cannot override Content-Type,
   * Authorization or X-CSRFToken — for protocol headers, not credentials.
   */
  headers?: Record<string, string>;
  /**
   * Status of a successful response. Needed when two 2xx codes share a body
   * shape (restock: 201 created vs 200 already-registered).
   */
  onStatus?: (status: number) => void;
};

const MUTATION_METHODS = new Set(["POST", "PATCH", "PUT", "DELETE"]);

/**
 * True for a load-shed (503 `overloaded`): the server refused before doing
 * the work, so the caller should keep its state and retry, never treat it as
 * a completed or rejected operation.
 */
export function isOverload(err: unknown): boolean {
  return (
    err instanceof ApiError &&
    err.status === 503 &&
    err.extras?.code === "overloaded"
  );
}

/**
 * Double-submit CSRF: the backend requires `X-CSRFToken` matching the
 * `csrftoken` cookie on unsafe methods, including guest carts whose identity
 * is the cookie. The token is replayed from the cookie. Exported for the
 * refresh call in tokens.ts, which bypasses apiFetch.
 */
export function csrfTokenFromCookie(): string | null {
  if (typeof document === "undefined") return null;
  const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
  return match ? decodeURIComponent(match[1]) : null;
}

/**
 * Normalize DRF shapes: the SPEC-9-03 envelope (details promoted to field
 * errors/extras) plus legacy flat `{error}`/`{detail}`/field arrays.
 */
function parseErrorBody(
  body: unknown,
  fallback: string,
): {
  message: string;
  fieldErrors?: FieldErrors;
  extras?: Record<string, unknown>;
} {
  if (body && typeof body === "object") {
    const b = body as Record<string, unknown>;
    const fieldErrors: FieldErrors = {};
    const extras: Record<string, unknown> = {};
    let first = "";
    const takeValue = (key: string, value: unknown) => {
      if (Array.isArray(value)) {
        const msgs = value.map(String);
        fieldErrors[key] = msgs;
        if (!first) first = msgs[0];
      } else if (
        (key === "error" || key === "detail") &&
        typeof value === "string"
      ) {
        if (!first) first = value;
      } else {
        extras[key] = value;
      }
    };
    for (const [key, value] of Object.entries(b)) {
      if (
        key === "details" &&
        value &&
        typeof value === "object" &&
        !Array.isArray(value)
      ) {
        // SPEC-9-03 envelope: field errors and scalar context live here.
        for (const [dk, dv] of Object.entries(value as Record<string, unknown>)) {
          takeValue(dk, dv);
        }
      } else {
        takeValue(key, value);
      }
    }
    const result: {
      message: string;
      fieldErrors?: FieldErrors;
      extras?: Record<string, unknown>;
    } = { message: first || fallback };
    if (Object.keys(fieldErrors).length > 0) result.fieldErrors = fieldErrors;
    if (Object.keys(extras).length > 0) result.extras = extras;
    return result;
  }
  return { message: fallback };
}

/** `credentials: include` is mandatory: the guest cart is a session cookie. */
export async function apiFetch<T>(
  path: string,
  opts: Opts = {},
  isRetry = false,
): Promise<T> {
  const method = opts.method ?? "GET";
  const headers: Record<string, string> = {};
  if (opts.headers) Object.assign(headers, opts.headers);
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  if (opts.auth) {
    const token = getAccessToken();
    if (token) headers.Authorization = `Bearer ${token}`;
  }
  if (MUTATION_METHODS.has(method)) {
    const csrfToken = csrfTokenFromCookie();
    if (csrfToken) headers["X-CSRFToken"] = csrfToken;
  }

  const init: RequestInit & { next?: { revalidate: number } } = {
    method,
    headers,
    credentials: "include",
    body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
  };
  if (opts.revalidate !== undefined) init.next = { revalidate: opts.revalidate };

  const res = await fetch(`${API_BASE}${path}`, init);

  // Single silent refresh, then one retry. No loops: the refresh itself
  // clears the session only on a definitive rejection, so a shed or network
  // failure is surfaced as a retryable overload instead of a 401 that reads
  // as a sign-out.
  if (res.status === 401 && opts.auth && !isRetry) {
    const refresh = await refreshSession();
    if (refresh.access) return apiFetch<T>(path, opts, true);
    if (refresh.retryable) {
      throw new ApiError(503, "The server is busy. Retry shortly.", undefined, {
        code: "overloaded",
      });
    }
  }

  if (!res.ok) {
    let body: unknown = null;
    try {
      body = await res.json();
    } catch {
      // empty body
    }
    const { message, fieldErrors, extras } = parseErrorBody(
      body,
      `Request failed (${res.status})`,
    );
    const retryAfter = Number(res.headers.get("Retry-After"));
    throw new ApiError(
      res.status,
      message,
      fieldErrors,
      extras,
      retryAfter > 0 ? retryAfter * 1000 : undefined,
    );
  }

  opts.onStatus?.(res.status);
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}
