import Link from "next/link";
import LinkPending from "@/components/LinkPending";
import PaginationNav from "@/components/PaginationNav";

type Props = {
  currentPage: number;
  totalPages: number;
  buildHref: (page: number) => string;
};

function pageWindow(current: number, total: number): (number | "gap")[] {
  if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1);
  const pages = new Set<number>(
    [1, total, current - 1, current, current + 1].filter(
      (p) => p >= 1 && p <= total,
    ),
  );
  const sorted = [...pages].sort((a, b) => a - b);
  const out: (number | "gap")[] = [];
  let prev = 0;
  for (const p of sorted) {
    if (p - prev > 1) out.push("gap");
    out.push(p);
    prev = p;
  }
  return out;
}

/**
 * 44px touch target applied unconditionally: the `lg:` size variants are not
 * in the production stylesheet, so an a11y fix must not emit new utilities.
 */
const pageLinkClass =
  "flex h-11 min-w-11 items-center justify-center px-2 text-sm transition-colors hover:text-bronze";

export default function Pagination({
  currentPage,
  totalPages,
  buildHref,
}: Props) {
  const prevHref = currentPage > 1 ? buildHref(currentPage - 1) : null;
  const nextHref =
    currentPage < totalPages ? buildHref(currentPage + 1) : null;

  return (
    <PaginationNav page={currentPage}>
      {prevHref ? (
        <Link href={prevHref} rel="prev" className={pageLinkClass}>
          ← Prev
          <LinkPending />
        </Link>
      ) : (
        <span aria-disabled="true" className={`${pageLinkClass} opacity-40`}>
          ← Prev
        </span>
      )}

      {pageWindow(currentPage, totalPages).map((entry, index) =>
        entry === "gap" ? (
          <span key={`gap-${index}`} className="px-1 text-sm text-ink-secondary">
            …
          </span>
        ) : entry === currentPage ? (
          <span
            key={entry}
            aria-current="page"
            tabIndex={-1}
            className="flex h-11 min-w-11 items-center justify-center bg-ink px-2 text-sm text-paper"
          >
            {entry}
          </span>
        ) : (
          <Link key={entry} href={buildHref(entry)} className={pageLinkClass}>
            {entry}
            <LinkPending />
          </Link>
        ),
      )}

      {nextHref ? (
        <Link href={nextHref} rel="next" className={pageLinkClass}>
          Next →
          <LinkPending />
        </Link>
      ) : (
        <span aria-disabled="true" className={`${pageLinkClass} opacity-40`}>
          Next →
        </span>
      )}
    </PaginationNav>
  );
}
