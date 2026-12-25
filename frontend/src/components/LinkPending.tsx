"use client";

import { useLinkStatus } from "next/link";

/** Marks the enclosing link's navigation as in flight, for `data-pending` styles. */
export default function LinkPending() {
  return useLinkStatus().pending ? <span hidden data-pending /> : null;
}
