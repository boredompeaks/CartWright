import type { Metadata } from "next";
import GuestOrderView from "@/components/orders/GuestOrderView";

export const metadata: Metadata = {
  title: "Your order",
  robots: { index: false, follow: false },
};

export default async function GuestOrderPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { payment } = await searchParams;
  return (
    <div className="mx-auto max-w-6xl px-4 py-10 sm:px-6">
      <GuestOrderView paymentSuccess={payment === "success"} />
    </div>
  );
}
