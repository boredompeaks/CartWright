"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { ApiError } from "@/lib/api";
import { markPaymentOpened } from "@/lib/guest-token";
import { createPayment, verifyPayment } from "@/lib/orders-api";
import { loadRazorpay } from "@/lib/razorpay";
import { site } from "@/lib/site";
import { formatMoney } from "@/lib/money";
import type { Order, PaymentSession } from "@/lib/types";

/**
 * A 409 from verify is a captured payment whose order cannot be fulfilled
 * (contact-support dead end, never retried). A lock timeout (sqlstate
 * 55P03) is different: it is contention, not a captured payment, and on a
 * money path the server answers it as a retryable 503 - the signed
 * callback is resubmitted, never a second payment.
 */
export type PayPhase =
  | { kind: "ready" }
  | { kind: "working"; label: string }
  | { kind: "dismissed" }
  | { kind: "verify-error"; message: string }
  | { kind: "maybe-processed" }
  | { kind: "captured-dead-end" }
  | { kind: "failed"; message: string };

export type PaymentContact = { name?: string; email?: string; phone?: string };

export default function PaymentLauncher({
  order,
  contact,
  buttonLabel,
  guest = false,
  onWindowOpen,
}: {
  order: Order;
  contact: PaymentContact;
  buttonLabel?: string;
  /** Pays with the held guest order token; links avoid account pages. */
  guest?: boolean;
  onWindowOpen?: () => void;
}) {
  const orderHref = guest ? "/orders/guest" : `/orders/${order.id}`;
  const router = useRouter();
  const queryClient = useQueryClient();
  const [phase, setPhase] = useState<PayPhase>({ kind: "ready" });
  // The signed gateway callback, kept so a retryable confirmation failure
  // (e.g. a 503 while the provider record is re-read) resubmits verification
  // instead of opening a second payment for an already-captured payment.
  const [pendingConfirm, setPendingConfirm] = useState<{
    razorpay_order_id: string;
    razorpay_payment_id: string;
    razorpay_signature: string;
  } | null>(null);

  const startPayment = () => {
    setPhase({ kind: "working", label: "Contacting payment gateway…" });
    let session: PaymentSession;
    createPayment(order.id, guest)
      .then((s) => {
        session = s;
        return loadRazorpay();
      })
      .then((loaded) => {
        if (!loaded) {
          setPhase({
            kind: "failed",
            message:
              "Could not load the payment gateway. Check your connection and try again.",
          });
          return;
        }
        const rzp = new window.Razorpay!({
          key: session.key_id,
          amount: session.amount,
          currency: session.currency,
          name: site.name,
          description: `Order #${order.id}`,
          order_id: session.razorpay_order_id,
          prefill: {
            name: contact.name,
            email: contact.email,
            contact: contact.phone,
          },
          // Razorpay's checkout iframe is outside this document and cannot
          // read CSS custom properties, so the bronze token is a literal.
          theme: { color: "#8C5338" },
          handler: (response) => {
            void confirmPayment(response);
          },
          modal: {
            ondismiss: () => {
              setPhase({ kind: "dismissed" });
            },
          },
        });
        setPhase({
          kind: "working",
          label: "Complete the payment in the secure window.",
        });
        markPaymentOpened(order.order_number);
        onWindowOpen?.();
        rzp.open();
      })
      .catch((err: unknown) => {
        setPhase({
          kind: "failed",
          message:
            err instanceof ApiError
              ? err.message
              : "Could not start the payment. Try again.",
        });
      });
  };

  const confirmPayment = (response: {
    razorpay_order_id: string;
    razorpay_payment_id: string;
    razorpay_signature: string;
  }) => {
    setPendingConfirm(response);
    setPhase({ kind: "working", label: "Confirming your payment…" });
    verifyPayment(
      {
        razorpay_order_id: response.razorpay_order_id,
        razorpay_payment_id: response.razorpay_payment_id,
        razorpay_signature: response.razorpay_signature,
        order_id: order.id,
      },
      guest,
    )
      .then(() => {
        queryClient.invalidateQueries({ queryKey: ["cart"] });
        queryClient.invalidateQueries({ queryKey: ["orders"] });
        router.push(`${orderHref}?payment=success`);
      })
      .catch((err: unknown) => {
        if (err instanceof ApiError) {
          if (err.extras?.sqlstate === "55P03") {
            // Contention on the payment row, not a captured payment: retry
            // the same callback. The server answers a money path with 503,
            // so this is keyed on the sqlstate, never on the 409 status.
            setPhase({
              kind: "verify-error",
              message: "The payment is still being confirmed. Try again.",
            });
          } else if (err.status === 409) {
            // Money captured, fulfilment failed: dead end, never retry.
            setPhase({ kind: "captured-dead-end" });
          } else if (
            err.status === 400 &&
            /already been processed/i.test(err.message)
          ) {
            // A previous verify may have succeeded; never re-open payment.
            setPhase({ kind: "maybe-processed" });
          } else {
            setPhase({ kind: "verify-error", message: err.message });
          }
        } else {
          setPhase({
            kind: "verify-error",
            message: "We lost the connection while confirming. Try again.",
          });
        }
      });
  };

  if (phase.kind === "captured-dead-end") {
    return (
      <div
        data-testid="captured-dead-end"
        className="border border-bronze p-6"
        role="alert"
      >
        <h3 className="font-display text-xl tracking-tight text-ink">
          Payment received — order not completed.
        </h3>
        <p className="mt-3 text-sm text-ink-secondary">
          Your payment for order #{order.id} was captured, but the order
          could not be fulfilled (an item became unavailable). Our team
          reconciles this manually — please contact support and quote order
          #{order.id}.
        </p>
        <p className="mt-3 text-sm text-ink">
          Do not retry this payment — it has already been charged.
        </p>
        <Link
          href={orderHref}
          className="mt-4 inline-block text-sm underline underline-offset-4 transition-colors hover:text-bronze"
        >
          View order status
        </Link>
      </div>
    );
  }

  if (phase.kind === "maybe-processed") {
    return (
      <div className="border border-hairline p-6" role="alert">
        <h3 className="font-display text-xl tracking-tight">
          Your payment may have gone through.
        </h3>
        <p className="mt-3 text-sm text-ink-secondary">
          We couldn&apos;t confirm it just now, and starting another payment
          could double-charge you. Check your orders — if it isn&apos;t
          marked confirmed, contact support.
        </p>
        <Link
          href={guest ? orderHref : "/orders"}
          className="mt-4 inline-block bg-ink px-6 py-3 text-sm text-paper transition-colors hover:bg-bronze"
        >
          {guest ? "View order" : "View orders"}
        </Link>
      </div>
    );
  }

  if (phase.kind === "working") {
    return (
      <p className="text-sm text-ink-secondary" role="status" aria-live="polite">
        {phase.label}
      </p>
    );
  }

  if (phase.kind === "dismissed" || phase.kind === "verify-error") {
    return (
      <div className="border border-hairline p-6">
        <h3 className="font-display text-xl tracking-tight">
          {phase.kind === "dismissed"
            ? "Payment not completed."
            : "We couldn't confirm your payment."}
        </h3>
        {"message" in phase && phase.message ? (
          <p className="mt-2 text-sm text-bronze">{phase.message}</p>
        ) : (
          <p className="mt-2 text-sm text-ink-secondary">
            The order stays pending — nothing was charged yet.
          </p>
        )}
        <div className="mt-4 flex gap-3">
          <button
            type="button"
            data-testid="retry-payment"
            onClick={
              phase.kind === "verify-error" && pendingConfirm
                ? () => confirmPayment(pendingConfirm)
                : startPayment
            }
            className="bg-ink px-6 py-3 text-sm text-paper transition-colors hover:bg-bronze"
          >
            {phase.kind === "verify-error" && pendingConfirm
              ? "Retry confirmation"
              : "Retry payment"}
          </button>
        </div>
        <p className="mt-3 text-xs text-ink-secondary">
          {phase.kind === "verify-error" && pendingConfirm
            ? "Retrying resubmits the confirmation for the payment already made — it does not charge you again."
            : "Retrying reuses this order's existing payment session — you won't be charged twice for a completed payment."}
        </p>
      </div>
    );
  }

  if (phase.kind === "failed") {
    return (
      <div className="border border-hairline p-6" role="alert">
        <p className="text-sm text-bronze">{phase.message}</p>
        <button
          type="button"
          onClick={startPayment}
          className="mt-4 bg-ink px-6 py-3 text-sm text-paper transition-colors hover:bg-bronze"
        >
          Try again
        </button>
      </div>
    );
  }

  return (
    <div>
      <button
        type="button"
        data-testid={buttonLabel?.startsWith("Complete") ? "resume-payment" : "pay-button"}
        onClick={startPayment}
        className="bg-ink px-8 py-3 text-sm text-paper transition-colors hover:bg-bronze"
      >
        {buttonLabel ?? `Pay ${formatMoney(order.total_amount, order.currency)}`}
      </button>
      <p className="mt-3 text-xs text-ink-secondary">
        A secure Razorpay window will open. Complete the payment there.
      </p>
    </div>
  );
}
