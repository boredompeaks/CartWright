# Held payments — operator steps

A held payment is money the gateway captured for an order the store will not
fulfil (stock or coupon ran out, or the order was already cancelled).
Automatic refunds are off by default, so staff settle it by hand. Refunding
needs the `finance` or `admin` role. Commands run from the deploy directory.

**Never refund an order that the store does not show as paid** ("Paid at"
filled in). See step 5.

## 1. Find held payments

Alerts ("Stranded capture held", "held capture without refund") go to
`ALERT_RECIPIENTS`, but not every case sends one and they are not repeated for
ever. Run this daily:

```sh
docker compose exec backend python manage.py shell -c 'from orders.models import Order; [print(o.id, o.order_number, o.status, o.payment_status, o.total_amount, o.razorpay_payment_id) for o in Order.objects.filter(held_for_refund_at__isnull=False).exclude(payment_status="refunded")]'
```

In the admin order list a held order has "Paid at" filled in while its status is
still `pending` or `cancelled`.

## 2. Check the gateway dashboard first

Search for the order's "Razorpay payment id". Do this before every refund and
every retry.

- Captured, with no refund: go to step 3.
- Already refunded in full, or a refund is in progress: **do not refund again**.
  Go to step 4. The store records a dashboard refund from the `refund.processed`
  webhook; if it does not, escalate.

## 3. Refund in the admin

Orders → tick that one order → "Issue a refund for the selected order" → leave
the amount blank (the whole balance), give a reason, submit **once**. Do not
refund on the dashboard as well. The order holds no stock and used no coupon,
so there is nothing else to correct.

## 4. Confirm the store recorded it

- The order shows "Refunded at".
- Admin → Refunds shows the refund as `Processed`, with the same gateway refund
  id as the dashboard.
- Then tick the order and run "Cancel selected (unpaid only)" to take a
  `pending` one out of the queue.

### The refund did not go through

Read the row, replacing `ORDER_ID` with the number from step 1:

```sh
docker compose exec backend python manage.py shell -c 'from orders.models import Refund; print(*Refund.objects.filter(order_id=ORDER_ID).values_list("id", "amount", "status", "failure_code", "gateway_refund_id"), sep="\n")'
```

Check the dashboard again (step 2), then:

- `failed` / `provider_refused`: no money moved. Fix the cause shown in the log
  (for example gateway balance) and repeat step 3.
- `pending`: the outcome is unknown and the store blocks a second refund. Wait
  10 minutes, then run:

  ```sh
  docker compose exec backend python manage.py sweep_refund_reservations
  docker compose exec backend python manage.py reconcile_refund_attempts --order ORDER_ID --dry-run
  docker compose exec backend python manage.py reconcile_refund_attempts --order ORDER_ID
  ```

  It either records the gateway's refund (step 4) or proves there is none, after
  which you may repeat step 3. On "operator review", stop and escalate. If the
  order already shows "Refunded at", nothing more is needed.

## 5. The gateway has money but the store does not show the order as paid

Do not refund yet. With the worker and beat running and maintenance mode off,
the store applies a capture by itself, within about an hour at worst. To run it
now:

```sh
docker compose exec backend python manage.py heal_stranded_captures
```

Then start again at step 1. If the order still is not paid, escalate.

Only for money the store will never attach to an order, refund that **payment**
in full on the dashboard:

- wrong amount or currency for its order: first cancel the unpaid order in the
  admin (if the admin refuses, wait);
- no order in this store (check the account is not shared with another store);
- a second captured payment for an order already paid: refund the one that is
  *not* the order's "Razorpay payment id".

The store keeps no refund record for these, so reconciliation may report "has no
local refund row" once. Note the payment and refund ids in your ticket.
