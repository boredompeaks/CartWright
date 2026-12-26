import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import OrderDetailView from "./OrderDetailView";
import OrderStatusBadge from "./OrderStatusBadge";

const order = vi.hoisted(() => ({ current: {} as Record<string, unknown> }));

vi.mock("@/lib/auth", () => ({ useAuth: () => ({ status: "authenticated" }) }));
vi.mock("@tanstack/react-query", () => ({
  useQuery: () => ({ data: order.current, isPending: false, isError: false }),
}));
vi.mock("./ShipmentTracking", () => ({ default: () => null }));

const COD = {
  id: 7,
  order_number: "ORD-2026-000007",
  status: "pending",
  payment_status: "cod_pending",
  payment_method: "cod",
  fulfilment_status: "unfulfilled",
  total_amount: "1050.00",
  discount_amount: "0.00",
  shipping_amount: "50.00",
  currency: "INR",
  created_at: "2026-12-01T00:00:00Z",
  items: [],
};

function detail(overrides: Record<string, unknown> = {}) {
  order.current = { ...COD, ...overrides };
  return renderToStaticMarkup(
    <OrderDetailView orderId={7} paymentSuccess={false} />,
  );
}

describe("a cash-on-delivery order page", () => {
  it("shows the amount due, with no payment panel and no paid claim", () => {
    const html = detail();
    expect(html).toContain("₹1,050.00 is due in cash on delivery.");
    expect(html).toContain("Due on delivery");
    expect(html).not.toContain("resume-payment-panel");
    expect(html).not.toMatch(/Pending payment|Payment received/);
  });

  it("drops the due notice once cancelled or collected", () => {
    expect(detail({ status: "cancelled" })).not.toContain("cod-due-banner");
    expect(detail({ payment_status: "cod_collected" })).not.toContain(
      "cod-due-banner",
    );
  });

  it("labels the ledger badge as placed and due", () => {
    const html = renderToStaticMarkup(
      <OrderStatusBadge status="pending" paymentStatus="cod_pending" />,
    );
    expect(html).toContain(">Placed<");
    expect(html).toContain("Due on delivery");
  });
});
