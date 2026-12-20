"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
} from "react";
import { apiFetch, ApiError, isOverload } from "./api";
import { clearGuestToken } from "./guest-token";
import { buildLoginBody, loginEndpoint, type LoginSurface } from "./mfa";
import { forgetShipping } from "./shipping-store";
import {
  clearTokens,
  decodeJwtUserId,
  getAccessToken,
  hasSessionHint,
  refreshAccessToken,
  refreshRetryAfterMs,
  setTokens,
  subscribeSession,
} from "./tokens";

export type AuthStatus = "loading" | "authenticated" | "anonymous";

type AuthContextValue = {
  status: AuthStatus;
  userId: number | null;
  /** The customer door has no MFA field; the staff door enforces TOTP. */
  login: (
    surface: LoginSurface,
    username: string,
    password: string,
    totp?: string,
  ) => Promise<void>;
  /**
   * Resolves true once the local session is gone (server confirmed, or a
   * definitive rejection), false when the call was shed and the server
   * session may still be valid. Callers close sign-out UI only on true.
   */
  logout: () => Promise<boolean>;
};

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [status, setStatus] = useState<AuthStatus>("loading");
  const [userId, setUserId] = useState<number | null>(null);

  // The refresh token is HttpOnly, so a non-secret hint decides whether the
  // one throttled refresh probe is worth making; no hint means anonymous.
  useEffect(() => {
    if (!hasSessionHint()) {
      setStatus("anonymous");
      return;
    }
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const attempt = (retriesLeft: number) => {
      refreshAccessToken().then((access) => {
        if (cancelled) return;
        if (access) {
          setUserId(decodeJwtUserId(access));
          setStatus("authenticated");
        } else if (retriesLeft > 0 && hasSessionHint()) {
          // A shed refresh is not a logout: retry once after Retry-After.
          timer = setTimeout(() => attempt(retriesLeft - 1), refreshRetryAfterMs());
        } else {
          setStatus("anonymous");
        }
      });
    };
    attempt(1);
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, []);

  // The boot probe may give up while the cookie is still valid; a later
  // silent refresh (apiFetch's 401 retry) restores the token store only, so
  // mirror it here or the order views stay walled behind a stale
  // "anonymous" (PR364-r6).
  useEffect(
    () =>
      subscribeSession(() => {
        const access = getAccessToken();
        if (access) {
          setUserId(decodeJwtUserId(access));
          setStatus("authenticated");
        } else {
          setUserId(null);
          setStatus("anonymous");
        }
      }),
    [],
  );

  const login = useCallback(
    async (
      surface: LoginSurface,
      username: string,
      password: string,
      totp?: string,
    ) => {
      // Only the access token is returned; the refresh token stays an
      // HttpOnly cookie and never enters JS-readable storage.
      const data = await apiFetch<{ access: string }>(loginEndpoint(surface), {
        method: "POST",
        body: buildLoginBody(surface, { username, password }, totp),
      });
      setTokens(data.access);
      setUserId(decodeJwtUserId(data.access));
      setStatus("authenticated");
    },
    [],
  );

  const logout = useCallback((): Promise<boolean> => {
    // Only the backend can revoke the HttpOnly cookie, so local state clears
    // once the call settles: a shed leaves the server session valid, and
    // clearing locally would be a half-logout another tab outlives. One retry
    // after Retry-After, then keep the session and report failure so the
    // caller can keep its sign-out UI open (PR364-r5).
    const finish = () => {
      clearTokens();
      // Saved checkout details are PII and must not outlive logout.
      forgetShipping();
      // Explicit logout is the only clear point for the guest order token.
      clearGuestToken();
      setUserId(null);
      setStatus("anonymous");
      return true;
    };
    const attempt = (retriesLeft: number): Promise<boolean> =>
      apiFetch("/api/v1/account/logout/", {
        method: "POST",
        auth: true,
      }).then(finish, (err) => {
        if (isOverload(err) && retriesLeft > 0) {
          return new Promise<boolean>((resolve) => {
            setTimeout(
              () => resolve(attempt(retriesLeft - 1)),
              refreshRetryAfterMs(),
            );
          });
        }
        // Only a definitive rejection proves the HttpOnly cookie is gone; a
        // network error or 5xx/429 leaves it valid, so keep the local session
        // and report failure instead of half-logging-out (PR364-r6).
        if (err instanceof ApiError && err.status === 401) return finish();
        return false;
      });
    return attempt(1);
  }, []);

  return (
    <AuthContext.Provider value={{ status, userId, login, logout }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within AuthProvider");
  return ctx;
}
