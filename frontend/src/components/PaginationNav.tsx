"use client";

import { useEffect, useRef, type ReactNode } from "react";

/**
 * A page change can remove the focused control (it turns into the current or a
 * disabled page); focus then moves to the current page instead of the body.
 */
export default function PaginationNav({
  page,
  children,
}: {
  page: number;
  children: ReactNode;
}) {
  const ref = useRef<HTMLElement>(null);
  const hadFocus = useRef(false);

  useEffect(() => {
    if (!hadFocus.current || document.activeElement !== document.body) return;
    ref.current
      ?.querySelector<HTMLElement>('[aria-current="page"]')
      ?.focus({ preventScroll: true });
  }, [page]);

  return (
    <nav
      ref={ref}
      aria-label="Pagination"
      className="mt-14 flex items-center justify-center gap-1"
      onFocus={() => (hadFocus.current = true)}
      onBlur={(event) => {
        const next = event.relatedTarget;
        if (next && !ref.current?.contains(next)) hadFocus.current = false;
      }}
    >
      {children}
    </nav>
  );
}
