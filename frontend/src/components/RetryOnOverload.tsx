"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState, useTransition, type ReactNode } from "react";

const DEFAULT_DELAY_MS = 2000;
const MAX_DELAY_MS = 5000;
const JITTER_MS = 500;

/**
 * Re-renders the route once after a shed read, holding the last good results
 * meanwhile. `children` shows only if that second answer is shed too.
 */
export default function RetryOnOverload({
  queryKey,
  overloaded,
  retryAfterMs = DEFAULT_DELAY_MS,
  keep,
  placeholder,
  children,
}: {
  queryKey: string;
  overloaded: boolean;
  retryAfterMs?: number;
  /** True when `children` are results worth holding. */
  keep: boolean;
  /** Shown while waiting with nothing to hold. */
  placeholder: ReactNode;
  children: ReactNode;
}) {
  const router = useRouter();
  const [, startTransition] = useTransition();
  const [held, setHeld] = useState<ReactNode>(null);
  const [retriedKey, setRetriedKey] = useState<string | null>(null);
  const waiting = overloaded && retriedKey !== queryKey;

  if (keep && held !== children) setHeld(children);
  if (!overloaded && retriedKey !== null) setRetriedKey(null);

  useEffect(() => {
    if (!waiting) return;
    const delay =
      Math.min(retryAfterMs, MAX_DELAY_MS) + Math.random() * JITTER_MS;
    let timer: ReturnType<typeof setTimeout>;
    const retry = () => {
      // A navigation in flight brings its own answer; refreshing now would
      // fetch the new query twice.
      if (document.querySelector("[data-pending]")) {
        timer = setTimeout(retry, delay);
        return;
      }
      // One transition: "retried" becomes visible with the new answer.
      startTransition(() => {
        router.refresh();
        setRetriedKey(queryKey);
      });
    };
    timer = setTimeout(retry, delay);
    return () => clearTimeout(timer);
  }, [waiting, queryKey, retryAfterMs, router]);

  // Held results belong to the previous query: dimmed, and not clickable.
  const stale = waiting && held !== null;
  // `inert` hides its subtree from assistive technology, so the busy flag and
  // the announcement stay outside it.
  return (
    <div className="relative" aria-busy={waiting}>
      <p
        role="status"
        className="absolute inset-x-0 -top-5 text-center text-sm text-ink-secondary"
      >
        {stale ? "Updating results…" : ""}
      </p>
      <div inert={stale} className={stale ? "opacity-60" : undefined}>
        {waiting ? (held ?? placeholder) : children}
      </div>
    </div>
  );
}
