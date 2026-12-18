import { API_BASE } from "./config";
import { csrfTokenFromCookie } from "./api";

/**
 * The refresh token is an HttpOnly cookie and never enters JS-readable
 * storage; only the short-lived access token lives here in memory.
 * "aurel.session" is a non-secret hint that gates the boot refresh probe.
 */
const SESSION_HINT_KEY = "aurel.session";

let accessToken: string | null = null;
let refreshInFlight: Promise<string | null> | null = null;
let retryAfterMs = 0;

export function getAccessToken(): string | null {
  return accessToken;
}

/** Memory-only by design: no token value is ever persisted. */
export function setTokens(access: string): void {
  accessToken = access;
  markSession();
}

export function clearTokens(): void {
  accessToken = null;
  try {
    localStorage.removeItem(SESSION_HINT_KEY);
  } catch {
    // ignore
  }
}

/** Non-secret hint that the backend may have set a refresh cookie. */
export function hasSessionHint(): boolean {
  try {
    return localStorage.getItem(SESSION_HINT_KEY) === "1";
  } catch {
    return false;
  }
}

function markSession(): void {
  try {
    localStorage.setItem(SESSION_HINT_KEY, "1");
  } catch {
    // Storage unavailable (private mode) — session-only auth.
  }
}

/** Server-requested delay before retrying a shed refresh (default 2 s). */
export function refreshRetryAfterMs(): number {
  return retryAfterMs > 0 ? retryAfterMs : 2000;
}

/** Single-flight: concurrent 401s share one refresh call. */
export function refreshAccessToken(): Promise<string | null> {
  if (!refreshInFlight) {
    refreshInFlight = doRefresh().finally(() => {
      refreshInFlight = null;
    });
  }
  return refreshInFlight;
}

async function doRefresh(): Promise<string | null> {
  try {
    // No token in the body: the backend reads its own HttpOnly cookie. The
    // CSRF header rides along because a guest session cookie may exist too.
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
    };
    const csrfToken = csrfTokenFromCookie();
    if (csrfToken) headers["X-CSRFToken"] = csrfToken;
    const res = await fetch(`${API_BASE}/api/v1/account/token/refresh/`, {
      method: "POST",
      headers,
      credentials: "include",
      body: JSON.stringify({}),
    });
    if (!res.ok) {
      // Only a definitive rejection clears the session. A shed refresh (503)
      // never reached the view, so the HttpOnly cookie may still be valid.
      const retrySeconds = Number(res.headers.get("Retry-After"));
      retryAfterMs =
        res.status === 503 && retrySeconds > 0 ? retrySeconds * 1000 : 0;
      // 400 is the endpoint's expired/missing-cookie answer.
      if ([400, 401, 403].includes(res.status)) clearTokens();
      return null;
    }
    retryAfterMs = 0;
    const data = (await res.json()) as { access?: string };
    if (!data.access) return null;
    accessToken = data.access;
    markSession();
    return data.access;
  } catch {
    // Network failure: keep the session for the next attempt.
    return null;
  }
}

/** The JWT carries only user_id; there is no /me endpoint. */
export function decodeJwtUserId(token: string): number | null {
  try {
    const part = token.split(".")[1];
    const json = atob(part.replace(/-/g, "+").replace(/_/g, "/"));
    const payload = JSON.parse(json) as { user_id?: number };
    return typeof payload.user_id === "number" ? payload.user_id : null;
  } catch {
    return null;
  }
}
