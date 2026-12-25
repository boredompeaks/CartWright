import type { OrderRecord } from "./orders-api";

/**
 * The backend refuses anything whose status is not `pending` and treats a
 * `failed` payment as retryable, so "payable" means payable and not captured.
 */
export function payable(order: OrderRecord): boolean {
  return (
    order.status === "pending" &&
    (order.payment_status === "pending" ||
      order.payment_status === "failed" ||
      order.payment_status === "authorized")
  );
}
