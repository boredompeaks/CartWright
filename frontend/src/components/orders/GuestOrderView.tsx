"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { ApiError } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { clearGuestToken, getGuestToken } from "@/lib/guest-token";
import { claimIntoAccount } from "@/lib/orders-api";
import GuestOrderRecovery from "./GuestOrderRecovery";
import OrderDetailView from "./OrderDetailView";

/** The order this tab's guest token opens; the URL carries no identifier. */
export default function GuestOrderView({
  paymentSuccess,
}: {
  paymentSuccess: boolean;
}) {
  const queryClient = useQueryClient();
  return (
    <OrderDetailView
      guest
      paymentSuccess={paymentSuccess}
      missing={
        <GuestOrderRecovery
          onRecovered={() => queryClient.resetQueries({ queryKey: ["orders", "guest"] })}
        />
      }
      footer={<KeepOrder />}
    />
  );
}

/** How to get back to this order later. */
function KeepOrder() {
  const { status } = useAuth();
  const router = useRouter();
  const [error, setError] = useState<string | null>(null);
  const [shown, setShown] = useState(false);

  const claim = () => {
    setError(null);
    claimIntoAccount()
      .then((order) => {
        clearGuestToken();
        router.replace(`/orders/${order.id}`);
      })
      .catch((err: unknown) => {
        setError(err instanceof ApiError ? err.message : "Could not add the order. Try again.");
      });
  };

  return (
    <section aria-labelledby="keep-order" className="mt-12 border border-hairline p-6 text-sm">
      <h2 id="keep-order" className="text-eyebrow uppercase text-ink">
        Keep this order
      </h2>
      <p className="mt-3 text-ink-secondary">
        This tab opens your order until you close it. On another device, go to{" "}
        <Link href="/track-order" className="underline underline-offset-4">
          Track order
        </Link>{" "}
        and ask for an emailed code with your order number and email.
      </p>
      {status === "authenticated" ? (
        <button
          type="button"
          onClick={claim}
          className="mt-4 bg-ink px-6 py-3 text-sm text-paper transition-colors hover:bg-bronze"
        >
          Add this order to my account
        </button>
      ) : (
        <p className="mt-3 text-ink-secondary">
          To keep it in an order history,{" "}
          <Link href="/register?next=/orders/guest" className="underline underline-offset-4">
            create an account
          </Link>{" "}
          or{" "}
          <Link href="/login?next=/orders/guest" className="underline underline-offset-4">
            sign in
          </Link>
          , then add it from this page.
        </p>
      )}
      {error && (
        <p role="alert" className="mt-3 text-danger">
          {error}
        </p>
      )}
      <button
        type="button"
        aria-expanded={shown}
        onClick={() => setShown((v) => !v)}
        className="mt-4 block underline underline-offset-4"
      >
        {shown ? "Hide order token" : "Show order token for tracking"}
      </button>
      {shown && <p className="mt-2 select-all break-all font-mono">{getGuestToken()}</p>}
    </section>
  );
}
