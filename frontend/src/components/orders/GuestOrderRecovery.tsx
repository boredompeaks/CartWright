"use client";

import { useEffect, useRef, useState } from "react";
import { ApiError } from "@/lib/api";
import { claimGuestOrder, requestClaimCode } from "@/lib/orders-api";
import { inputClass } from "@/lib/ui";

const buttonClass =
  "bg-ink px-6 py-3 text-sm text-paper transition-colors hover:bg-bronze disabled:opacity-60";

/**
 * Opens a guest order without its token: a one-time code goes to the order's
 * inbox. The server's answer is the same whether or not the pair matches.
 */
export default function GuestOrderRecovery({
  orderNumber,
  email,
  onRecovered,
}: {
  orderNumber?: string;
  email?: string;
  onRecovered: () => void;
}) {
  const [number, setNumber] = useState(orderNumber ?? "");
  const [address, setAddress] = useState(email ?? "");
  const [code, setCode] = useState("");
  const [sent, setSent] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  // The disabled submit button drops focus, so send it on to the code field.
  const [sends, setSends] = useState(0);
  const codeInput = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (sends > 0) codeInput.current?.focus();
  }, [sends]);

  const run = (work: () => Promise<void>) => async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setPending(true);
    try {
      await work();
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Could not reach the store. Try again.",
      );
    } finally {
      setPending(false);
    }
  };

  const field = (
    id: string,
    label: string,
    value: string,
    set: (value: string) => void,
    type = "text",
    ref?: React.Ref<HTMLInputElement>,
  ) => (
    <div>
      <label htmlFor={id} className="mb-2 block text-label-sm uppercase text-ink-secondary">
        {label}
      </label>
      <input
        id={id}
        ref={ref}
        type={type}
        value={value}
        onChange={(e) => set(e.target.value)}
        autoComplete={type === "email" ? "email" : "off"}
        className={`${inputClass} w-full`}
        required
      />
    </div>
  );

  return (
    <div className="border border-hairline p-6" data-testid="guest-recovery">
      <h2 className="font-display text-h3 tracking-tight">Open your order</h2>
      <p className="mt-2 text-sm text-ink-secondary">
        We email a one-time code to the address used at checkout. Your
        confirmation email has the order number.
      </p>
      <form
        className="mt-4 space-y-4"
        onSubmit={run(async () => {
          const res = await requestClaimCode(address.trim(), number.trim());
          setSent(res.message);
          setSends((count) => count + 1);
        })}
      >
        {!orderNumber && field("recover-number", "Order number", number, setNumber)}
        {!email && field("recover-email", "Email", address, setAddress, "email")}
        <button
          type="submit"
          disabled={pending || !number.trim() || !address.trim()}
          className={buttonClass}
        >
          {sent ? "Send another code" : "Email me a code"}
        </button>
      </form>
      <p role="status" className="mt-4 text-sm">
        {sent}
      </p>
      {sent && (
        <form
          className="mt-4 space-y-4"
          onSubmit={run(async () => {
            await claimGuestOrder(number.trim(), code.trim());
            onRecovered();
          })}
        >
          {field("recover-code", "Code from the email", code, setCode, "text", codeInput)}
          <button type="submit" disabled={pending || !code.trim()} className={buttonClass}>
            Open my order
          </button>
        </form>
      )}
      {error && (
        <p role="alert" className="mt-4 text-sm text-danger">
          {error}
        </p>
      )}
    </div>
  );
}
