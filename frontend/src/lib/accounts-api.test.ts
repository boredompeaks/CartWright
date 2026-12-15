import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  forgotUsername,
  register,
  requestPasswordReset,
  resendVerification,
  resetPassword,
  usernameAvailable,
  verifyEmail,
} from "./accounts-api";

/**
 * The accounts client targets the v1 account mount only; payloads and
 * methods are unchanged from the legacy mount it replaces.
 */
const here = fileURLToPath(new URL(".", import.meta.url));

const RUNTIME_SOURCES = [
  "accounts-api.ts",
  "mfa.ts",
  "tokens.ts",
  "auth.tsx",
  "../app/forgot-password/page.tsx",
  "../app/forgot-username/page.tsx",
  "../app/resend-verification/page.tsx",
];

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("accounts-api paths", () => {
  it("posts every call to its exact /api/v1/account/ twin", async () => {
    const calls: Array<{ url: string; init: RequestInit }> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
        calls.push({ url: String(input), init: init ?? {} });
        return new Response(JSON.stringify({ message: "ok" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    await register("boss", "boss@example.com", "S3cure-Passphrase!");
    await usernameAvailable("boss lady");
    await verifyEmail("uid-1", "tok-1");
    await resendVerification("boss@example.com");
    await forgotUsername("boss@example.com");
    await requestPasswordReset("boss@example.com");
    await resetPassword("uid-1", "tok-1", "N3w-Passphrase!");

    expect(calls.map((c) => c.url)).toEqual([
      expect.stringContaining("/api/v1/account/register/"),
      expect.stringContaining(
        "/api/v1/account/username-available/?username=boss%20lady",
      ),
      expect.stringContaining("/api/v1/account/verify-email/"),
      expect.stringContaining("/api/v1/account/resend-verification/"),
      expect.stringContaining("/api/v1/account/forgot-username/"),
      expect.stringContaining("/api/v1/account/password-reset/"),
      expect.stringContaining("/api/v1/account/password-reset/confirm/"),
    ]);
    for (const call of calls) {
      expect(call.url).not.toMatch(/\/api\/(?!v1\/)/);
    }
    expect(calls[0].init.method).toBe("POST");
    expect(JSON.parse(calls[0].init.body as string)).toEqual({
      username: "boss",
      email: "boss@example.com",
      password: "S3cure-Passphrase!",
    });
    expect(calls[1].init.method).toBe("GET");
    expect(JSON.parse(calls[6].init.body as string)).toEqual({
      uid: "uid-1",
      token: "tok-1",
      password: "N3w-Passphrase!",
    });
  });

  it("ships no legacy /api/ literal in the accounts runtime files", () => {
    for (const file of RUNTIME_SOURCES) {
      const source = readFileSync(join(here, file), "utf8");
      expect(source, file).toContain("/api/v1/account/");
      expect(source, file).not.toMatch(/\/api\/(?!v1\/)/);
    }
  });
});
