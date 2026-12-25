"use client";

import Link from "next/link";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ApiError } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { fetchOrderHistoryPage } from "@/lib/orders-api";
import { formatMoney } from "@/lib/money";
import OrderStatusBadge, { formatOrderDate } from "./OrderStatusBadge";

/**
 * A ledger, so the only motion is row hover. Pagination reads the backend's
 * `?page=`/`?page_size=` envelope and shows the pager only for >1 page.
 */
export default function OrdersListView() {
  const { status: authStatus } = useAuth();
  const [page, setPage] = useState(1);
  const { data, isPending, isError, error, refetch } = useQuery({
    // Keyed on the auth state so a recovered session refetches the 401'd page.
    queryKey: ["orders", page, authStatus],
    queryFn: () => fetchOrderHistoryPage(page),
    enabled: authStatus === "authenticated",
    retry: false,
  });

  if (authStatus === "loading" || (authStatus === "authenticated" && isPending)) {
    return (
      <p className="text-ink-secondary" role="status">
        Loading your orders…
      </p>
    );
  }

  if (authStatus === "anonymous" || (error instanceof ApiError && error.status === 401)) {
    return (
      <div className="border border-hairline p-10 text-center">
        <p className="font-display text-2xl tracking-tight">
          Sign in to see your orders.
        </p>
        <Link
          href="/login?next=/orders"
          className="mt-6 inline-block bg-ink px-6 py-3 text-sm text-paper transition-colors hover:bg-bronze"
        >
          Sign in
        </Link>
      </div>
    );
  }

  if (isError || !data) {
    return (
      <div className="border border-hairline p-10 text-center">
        <p className="text-ink-secondary">Couldn&apos;t load your orders.</p>
        <button
          type="button"
          onClick={() => refetch()}
          className="mt-4 bg-ink px-6 py-3 text-sm text-paper transition-colors hover:bg-bronze"
        >
          Try again
        </button>
      </div>
    );
  }

  if (data.results.length === 0) {
    return (
      <div className="border border-hairline p-16 text-center">
        <p className="font-display text-2xl tracking-tight">No orders yet.</p>
        <Link
          href="/products"
          className="mt-6 inline-block bg-ink px-6 py-3 text-sm text-paper transition-colors hover:bg-bronze"
        >
          Shop fragrances
        </Link>
      </div>
    );
  }

  return (
    <div>
      {/* The screen's ledger: border-t on the register, one border-b per
          entry, hover darkens the rule toward the screen's primary tone
          (house ink). Duration stays the page's one allowed motion token. */}
      <ul className="border-t border-hairline">
        {data.results.map((order) => {
          const itemSummary = order.items
            .map((item) => `${item.product_name} × ${item.quantity}`)
            .join(" · ");

          return (
            <li key={order.id}>
              <Link
                href={`/orders/${order.id}`}
                className="group block border-b border-hairline py-6 transition-colors duration-(--motion-hover-dur) hover:border-ink md:py-8"
              >
                <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-2">
                  <div className="flex flex-wrap items-baseline gap-x-3 gap-y-2 md:gap-x-4">
                    <h2 className="font-display text-h3 tracking-tight transition-colors duration-(--motion-hover-dur) group-hover:text-bronze">
                      Order #{order.order_number}
                    </h2>
                    <OrderStatusBadge
                      status={order.status}
                      paymentStatus={order.payment_status}
                      fulfilmentStatus={order.fulfilment_status}
                    />
                    <span className="text-sm text-ink-secondary">
                      {formatOrderDate(order.created_at)}
                    </span>
                  </div>
                  {/* Screen: mobile labels the figure ("TOTAL" eyebrow,
                      code.html line 43); desktop shows the bare amount. */}
                  <div className="flex w-full items-baseline justify-between md:w-auto md:justify-end md:gap-2">
                    <span className="text-eyebrow uppercase text-ink-secondary md:hidden">
                      Total
                    </span>
                    <span className="text-money tabular-nums lining-nums">
                      {formatMoney(order.total_amount, order.currency)}
                    </span>
                  </div>
                </div>
                <p className="mt-2 truncate text-sm text-ink-secondary">
                  {itemSummary}
                </p>
              </Link>
            </li>
          );
        })}
      </ul>

      {data.total_pages > 1 && (
        <nav
          aria-label="Order history pages"
          className="mt-8 flex items-center justify-between gap-4"
        >
          <button
            type="button"
            onClick={() => setPage((p) => Math.max(1, p - 1))}
            disabled={!data.previous_page}
            className="h-11 min-w-11 border border-field-border px-4 text-sm transition-colors hover:border-ink disabled:opacity-40"
          >
            ← Prev
          </button>
          <p className="text-sm text-ink-secondary tabular-nums lining-nums">
            Page {data.current_page} of {data.total_pages}
          </p>
          <button
            type="button"
            onClick={() => setPage((p) => p + 1)}
            disabled={!data.next_page}
            className="h-11 min-w-11 border border-field-border px-4 text-sm transition-colors hover:border-ink disabled:opacity-40"
          >
            Next →
          </button>
        </nav>
      )}
    </div>
  );
}
