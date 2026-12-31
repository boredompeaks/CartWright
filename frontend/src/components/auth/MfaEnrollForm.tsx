"use client";

import Link from "next/link";
import { useState } from "react";
import { apiFetch, ApiError } from "@/lib/api";
import {
  enrollmentConfirmRequest,
  enrollmentSetupRequest,
  isPlausibleCode,
  qrImageSource,
  recoveryCodesHref,
  recoveryCodesText,
  RECOVERY_CODES_FILENAME,
  type MfaRequest,
  type MfaSetup,
} from "@/lib/mfa";
import { inputClass } from "@/lib/ui";

type Phase =
  | { kind: "credentials" }
  | { kind: "scan"; setup: MfaSetup }
  | { kind: "enabled"; recoveryCodes: string[] };

/**
 * Both steps send username, password and the enrollment token because an
 * unenrolled account cannot hold a JWT yet. They stay in component state only;
 * the secret and recovery codes are rendered once and never persisted.
 */
export default function MfaEnrollForm() {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [token, setToken] = useState("");
  const [code, setCode] = useState("");
  const [phase, setPhase] = useState<Phase>({ kind: "credentials" });
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [copied, setCopied] = useState(false);
  const [saved, setSaved] = useState(false);

  const message = (err: unknown, fallback: string) =>
    err instanceof ApiError
      ? (err.fieldErrors?.code?.[0] ?? err.message)
      : fallback;

  const send = async <T,>(request: MfaRequest): Promise<T> => {
    setPending(true);
    setError(null);
    try {
      return await apiFetch<T>(request.path, {
        method: request.method,
        body: request.body,
      });
    } finally {
      setPending(false);
    }
  };

  const onSetup = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      const setup = await send<MfaSetup>(
        enrollmentSetupRequest({ username, password, token }),
      );
      setPhase({ kind: "scan", setup });
    } catch (err) {
      setError(
        message(
          err,
          "We couldn't start enrollment. Check your connection and try again.",
        ),
      );
    }
  };

  const onConfirm = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      const { recovery_codes } = await send<{ recovery_codes: string[] }>(
        enrollmentConfirmRequest({ username, password, token }, code),
      );
      setPhase({ kind: "enabled", recoveryCodes: recovery_codes });
      setCode("");
      setPassword("");
      setToken("");
    } catch (err) {
      setError(
        message(err, "We couldn't confirm that code. Try again in a moment."),
      );
    }
  };

  const onCopy = async (codes: string[]) => {
    try {
      await navigator.clipboard.writeText(recoveryCodesText(codes));
      setCopied(true);
    } catch {
      setError("Copying was blocked. Download the file instead.");
    }
  };

  if (phase.kind === "enabled") {
    return (
      <div className="space-y-4" role="status">
        <p className="text-sm">
          Multi-factor authentication is on. Sign in with your username,
          password and a fresh code from your authenticator app.
        </p>
        <div className="border border-hairline p-4 text-sm">
          <p>
            Save these recovery codes now; they are not shown again. If you
            lose your phone, each one signs you in once in place of the code.
          </p>
          <ul className="mt-2 space-y-1">
            {phase.recoveryCodes.map((recoveryCode) => (
              <li key={recoveryCode}>
                <code>{recoveryCode}</code>
              </li>
            ))}
          </ul>
          <div className="mt-4 flex gap-4">
            <button
              type="button"
              onClick={() => onCopy(phase.recoveryCodes)}
              className="underline underline-offset-4 hover:text-bronze"
            >
              {copied ? "Copied" : "Copy codes"}
            </button>
            <a
              href={recoveryCodesHref(phase.recoveryCodes)}
              download={RECOVERY_CODES_FILENAME}
              className="underline underline-offset-4 hover:text-bronze"
            >
              Download codes
            </a>
          </div>
        </div>
        {error && (
          <p role="alert" className="text-sm text-bronze">
            {error}
          </p>
        )}
        <label className="flex items-start gap-2 text-sm">
          <input
            type="checkbox"
            checked={saved}
            onChange={(e) => setSaved(e.target.checked)}
          />
          I have saved these codes somewhere safe.
        </label>
        {saved && (
          <Link
            href="/staff/login"
            className="underline underline-offset-4 transition-colors hover:text-bronze"
          >
            Continue to staff sign in
          </Link>
        )}
      </div>
    );
  }

  if (phase.kind === "scan") {
    const qr = qrImageSource(phase.setup);
    return (
      <form onSubmit={onConfirm} className="space-y-6" noValidate>
        <div>
          <h2 className="font-display text-xl">Scan, then confirm</h2>
          <ol className="mt-2 list-decimal space-y-1 pl-5 text-sm text-ink-secondary">
            <li>Open your authenticator app and add a new account.</li>
            <li>
              {qr
                ? "Scan the code, or type the setup key by hand."
                : "Enter the setup key below by hand."}
            </li>
            <li>Enter the 6-digit code it shows to finish.</li>
          </ol>
        </div>

        {qr && (
          <img
            src={qr}
            alt="QR code for adding this account to an authenticator app"
            width={192}
            height={192}
            className="border border-field-border bg-surface p-2"
          />
        )}

        {/* The manual fallback is always present: SPEC-20-9 renders the QR
            from the provisioning URI the backend already returns, but plenty
            of authenticator flows cannot scan (no camera, a desktop app that
            wants the key), and the secret is the last resort. */}
        <div className="space-y-3 border border-hairline p-4 text-sm">
          <p>
            <span className="block text-ink-secondary">Setup key</span>
            <code className="block break-all">{phase.setup.secret}</code>
          </p>
          <p>
            <span className="block text-ink-secondary">Setup link</span>
            <code className="block break-all">{phase.setup.otpauth_uri}</code>
          </p>
        </div>

        <div>
          <label htmlFor="enroll-code" className="mb-1 block text-sm">
            6-digit code from your app
          </label>
          <input
            id="enroll-code"
            type="text"
            inputMode="numeric"
            autoComplete="one-time-code"
            value={code}
            onChange={(e) => setCode(e.target.value)}
            className={`${inputClass} w-full`}
            required
          />
        </div>

        {error && (
          <p role="alert" className="text-sm text-bronze" aria-live="polite">
            {error}
          </p>
        )}

        <button
          type="submit"
          disabled={pending || !isPlausibleCode(code)}
          className="w-full bg-ink px-6 py-3 text-sm text-paper transition-colors hover:bg-bronze disabled:opacity-60"
        >
          {pending ? "Confirming…" : "Confirm and finish"}
        </button>
      </form>
    );
  }

  return (
    <form onSubmit={onSetup} className="space-y-4" noValidate>
      <p className="text-sm text-ink-secondary">
        Set up multi-factor authentication for your staff account. Some roles
        require it. Enter your credentials and the enrollment token an
        administrator sent you, then scan the code with your authenticator app.
      </p>
      <div>
        <label htmlFor="enroll-username" className="mb-1 block text-sm">
          Username
        </label>
        <input
          id="enroll-username"
          type="text"
          autoComplete="username"
          value={username}
          onChange={(e) => setUsername(e.target.value)}
          className={`${inputClass} w-full`}
          required
        />
      </div>
      <div>
        <label htmlFor="enroll-password" className="mb-1 block text-sm">
          Password
        </label>
        <input
          id="enroll-password"
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          className={`${inputClass} w-full`}
          required
        />
      </div>

      <div>
        <label htmlFor="enroll-token" className="mb-1 block text-sm">
          Enrollment token
        </label>
        <input
          id="enroll-token"
          type="text"
          autoComplete="off"
          spellCheck={false}
          value={token}
          onChange={(e) => setToken(e.target.value)}
          className={`${inputClass} w-full`}
          required
        />
      </div>

      {error && (
        <p role="alert" className="text-sm text-bronze" aria-live="polite">
          {error}
        </p>
      )}

      <button
        type="submit"
        disabled={pending || !username.trim() || !password || !token.trim()}
        className="w-full bg-ink px-6 py-3 text-sm text-paper transition-colors hover:bg-bronze disabled:opacity-60"
      >
        {pending ? "Generating…" : "Generate my setup key"}
      </button>
    </form>
  );
}