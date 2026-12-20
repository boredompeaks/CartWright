import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

/**
 * Source-level pins for the two auth doors: wordmark, error colour, field aria
 * wiring, verbatim server copy, recovery links and no motion.
 */

const authDir = fileURLToPath(new URL(".", import.meta.url));
const appDir = join(authDir, "../../app");

const read = (path: string) => readFileSync(path, "utf8");

const authShell = read(join(authDir, "AuthShell.tsx"));
const loginForm = read(join(authDir, "LoginForm.tsx"));
const registerForm = read(join(authDir, "RegisterForm.tsx"));
const loginPage = read(join(appDir, "login/page.tsx"));
const registerPage = read(join(appDir, "register/page.tsx"));
const authProvider = read(join(authDir, "../../lib/auth.tsx"));
const tokenStore = read(join(authDir, "../../lib/tokens.ts"));

/** Files swept by the no-motion and no-hex checks. */
const ownedSources = [authShell, loginForm, registerForm, loginPage, registerPage];

describe("AuthShell (§5.9 shared shell)", () => {
  it("renders the wordmark from the white-label manifest, never a literal", () => {
    expect(authShell).toContain("{site.name}");
    expect(authShell).not.toContain("Maison Aurel");
  });

  it("keeps the h1 on the --text-h1 step and the wordmark on --text-h3, centred", () => {
    expect(authShell).toMatch(/<h1[^>]*font-display text-h1/);
    expect(authShell).toMatch(/text-center font-display text-h3/);
  });

  it("stays a max-w-md centred column", () => {
    expect(authShell).toContain("mx-auto max-w-md");
  });
});

describe("LoginForm (§5.9 customer door)", () => {
  it("shows failure copy in --color-danger, never the bronze accent (CHANGE-2)", () => {
    expect(loginForm).toMatch(/role="alert"[^>]*text-danger/);
    expect(loginForm).not.toMatch(/role="alert"[^>]*text-bronze/);
  });

  it("renders every recovery link unconditionally (never branched on the error)", () => {
    for (const href of [
      "/staff/login",
      "/register",
      "/resend-verification",
      "/forgot-username",
      "/forgot-password",
    ]) {
      expect(loginForm).toContain(`href="${href}"`);
    }
    // The links must not live under an error-conditional block.
    const errorIdx = loginForm.indexOf("error && (");
    expect(errorIdx).toBeGreaterThan(-1);
    const blockEnd = loginForm.indexOf(")}", errorIdx);
    expect(blockEnd).toBeGreaterThan(errorIdx);
    expect(loginForm.slice(errorIdx, blockEnd)).not.toMatch(/href=/);
  });

  it("keeps the TOTP input behind the staff variant only (SPEC-20-10)", () => {
    const totpIdx = loginForm.indexOf('id="login-totp"');
    expect(totpIdx).toBeGreaterThan(-1);
    const guard = loginForm.lastIndexOf("variant === ", totpIdx);
    expect(guard).toBeGreaterThan(-1);
    expect(loginForm.slice(guard, guard + 19)).toBe('variant === "staff"');
    expect(loginPage).toContain('variant="customer"');
    expect(loginPage).not.toContain('variant="staff"');
  });

  it("reports the server's message verbatim on the customer door", () => {
    // Staff surfaces fieldErrors.totp; customer surfaces err.message.
    expect(loginForm).toContain('variant === "staff"');
    expect(loginForm).toContain("err.fieldErrors?.totp?.[0] ?? err.message");
    expect(loginForm).toMatch(/err\.message\)\s*:\s*err\.message/);
    expect(loginForm).toContain("Sign-in failed. Check your connection and try again.");
  });

  it("preserves the guest-wall next handoff (login → next ?? home)", () => {
    expect(loginPage).toContain("safeNext(");
    expect(loginPage).toContain("next={next}");
    expect(loginForm).toContain("router.push(next ?? \"/\")");
  });
});

describe("RegisterForm (§5.9)", () => {
  it("maps server field errors onto fields via aria-invalid + aria-describedby", () => {
    expect(registerForm.match(/aria-invalid=/g)?.length).toBe(3);
    for (const id of ["reg-username-err", "reg-email-err", "reg-password-err"]) {
      expect(registerForm).toContain(`"${id}"`);
    }
    // The hint stays wired alongside the username error description.
    expect(registerForm).toContain("reg-username-hint reg-username-err");
  });

  it("renders every field and form error in --color-danger (CHANGE-2)", () => {
    expect(registerForm).not.toMatch(/role="alert"[^>]*text-bronze/);
    expect(registerForm.match(/role="alert"[^>]*text-danger/g)?.length).toBeGreaterThanOrEqual(4);
  });

  it("shows the account-created states with SERVER copy verbatim", () => {
    expect(registerForm).toContain("setRegistered({ emailFailed: false, message: res.message })");
    expect(registerForm).toContain("setRegistered({ emailFailed: true, message: err.message })");
    // No invented headline may replace the server message.
    expect(registerForm).not.toContain("Check your email.");
    expect(registerForm).not.toContain("one step left");
  });

  it("gives the 503 state its own status surface plus the §5.9 resend link", () => {
    expect(registerForm).toMatch(/role="status" aria-live="polite"/);
    // The panel carries the resend link and no role="alert".
    const statusIdx = registerForm.indexOf('role="status" aria-live="polite"');
    expect(statusIdx).toBeGreaterThan(-1);
    const panelEnd = registerForm.indexOf("</div>", statusIdx);
    expect(panelEnd).toBeGreaterThan(statusIdx);
    const panel = registerForm.slice(statusIdx, panelEnd);
    expect(panel).toContain('href="/resend-verification"');
    expect(panel).not.toContain('role="alert"');
  });

  it("keeps the form on a shed (503 overloaded), resend only after creation", () => {
    expect(registerForm).toContain("isOverload(err)");
    expect(registerForm).toContain("setFormError(err.message)");
    expect(registerForm).toContain("err.status === 503");
    const overloadIdx = registerForm.indexOf("isOverload(err)");
    const emailFailIdx = registerForm.indexOf(
      "setRegistered({ emailFailed: true",
    );
    expect(emailFailIdx).toBeGreaterThan(overloadIdx);
  });

  it("keeps the live username-availability debounce wired to the hint", () => {
    expect(registerForm).toContain("usernameAvailable(trimmed)");
    expect(registerForm).toContain('id="reg-username-hint"');
    expect(registerForm).toContain("aria-live=\"polite\"");
  });

  it("takes the server's password policy as fieldErrors, never a client paraphrase", () => {
    // Password-policy messages render per message.
    expect(registerForm).toContain("fieldErrors.password?.map");
    expect(registerPage).toContain("<RegisterForm />");
  });
});

describe("shed responses keep the session", () => {
  it("refresh clears the session only on a definitive rejection", () => {
    expect(tokenStore).toContain("[400, 401, 403].includes(res.status)");
    expect(tokenStore).toContain("res.status === 503");
    expect(tokenStore).toContain('res.headers.get("Retry-After")');
  });

  it("the boot refresh retries after Retry-After instead of logging out", () => {
    expect(authProvider).toContain("refreshRetryAfterMs()");
    expect(authProvider).toContain("attempt(retriesLeft - 1)");
  });

  it("keeps the local session when logout is shed", () => {
    // The admission gate exempts logout, but the refresh inside it can still be
    // shed: clearing locally then would leave the HttpOnly cookie valid for
    // another tab (half-logout). Retry once, then keep the session (PR364-r4).
    expect(authProvider).toContain("isOverload(err)");
    expect(authProvider).toMatch(
      /isOverload\(err\)[\s\S]*attempt\(retriesLeft - 1\)/,
    );
  });
});

describe("motion, tokens and scope (§5.9 / A-2 / A-3)", () => {
  it("ships no entrance motion on any auth page (§5.9: motion: none)", () => {
    for (const src of ownedSources) {
      expect(src).not.toMatch(/@starting-style|animate-\w|-enter-dur|motion-enter/);
      expect(src).not.toMatch(/\bopacity-0\b|translate-y-\[|scale-\[/);
    }
  });

  it("uses no raw hex colour in the owned auth files", () => {
    for (const src of ownedSources) {
      expect(src).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    }
  });

  it("keeps LoginForm's two-surface contract (§5.12: the staff door stays as shipped)", () => {
    // The staff variant this component also serves must stay untouched.
    expect(loginForm).toContain('variant?: "customer" | "staff"');
    expect(loginForm).toContain('variant === "staff"');
  });
});
