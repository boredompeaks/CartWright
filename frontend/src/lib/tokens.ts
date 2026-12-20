import { API_BASE } from "./config";
import { csrfTokenFromCookie } from "./api";

/**
 * The refresh token is an HttpOnly cookie and never enters JS-readable
 * storage; only the short-lived access token lives here in memory.
 * "aurel.session" is a non-secret hint that gates the boot refresh probe.
 */
const SESSION_HINT_KEY = "aurel.session";

let accessToken: string | null = null;
let refreshInFlight: Promise<RefreshResult> | null = null;
let retryAfterMs = 0;
const sessionListeners = new Set<() => void>();

/** Observe access-token changes so the auth provider cannot show a stale
 * identity after a silent refresh (PR364-r6). */
export function subscribeSession(listener: () => void): () => void {
  sessionListeners.add(listener);
  return () => {
    sessionListeners.delete(listener);
  };
}

function notifySession(): void {
  for (const listener of sessionListeners) listener();
}

export type RefreshResult = {
  /** The new access token, or null when the refresh did not succeed. */
  access: string | null;
  /**
   * True when the failure was transient (shed, server error, network) and the
   * session was NOT rejected: callers must offer a retry, never a sign-in.
   */
  retryable: boolean;
};

export function getAccessToken(): string | null {
  return accessToken;
}

/** Memory-only by design: no token value is ever persisted. */
export function setTokens(access: string): void {
  accessToken = access;
  markSession();
  notifySession();
}

export function clearTokens(): void {
  accessToken = null;
  try {
    localStorage.removeItem(SESSION_HINT_KEY);
  } catch {
    // ignore
  }
  notifySession();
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
  return refreshSession().then((result) => result.access);
}

/**
 * Single-flight refresh keeping the retry-vs-rejected distinction: a shed or
 * network failure is retryable and leaves the session alone, while a
 * definitive rejection has already cleared it.
 */
export function refreshSession(): Promise<RefreshResult> {
  if (!refreshInFlight) {
    refreshInFlight = doRefresh().finally(() => {
      refreshInFlight = null;
    });
  }
  return refreshInFlight;
}

async function doRefresh(): Promise<RefreshResult> {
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
      const rejected = [400, 401, 403].includes(res.status);
      if (rejected) clearTokens();
      return { access: null, retryable: !rejected };
    }
    retryAfterMs = 0;
    const data = (await res.json()) as { access?: string };
    if (!data.access) return { access: null, retryable: true };
    accessToken = data.access;
    markSession();
    notifySession();
    return { access: data.access, retryable: false };
  } catch {
    // Network failure: keep the session for the next attempt.
    return { access: null, retryable: true };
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
