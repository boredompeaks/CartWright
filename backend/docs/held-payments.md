# Held payments — operator steps

A held payment is money the gateway captured for an order the store will not
fulfil (stock or coupon ran out, or the order was already cancelled).
Automatic refunds are off by default, so staff settle it by hand.

Who does what (a superuser can do all of it):

| Task | Who |
|---|---|
| Find held orders in the admin order list | `support`, `finance` or `admin` |
| Issue a refund, read Admin → Refunds | `finance` or `admin` |
| Cancel an order | `support` or `admin` (`finance` has no Cancel action) |
| Run the commands (from the deploy directory) | whoever has server access |
| Check or refund on the gateway | whoever has the gateway dashboard |

**Never refund an order that the store does not show as paid** ("Paid at"
filled in). See step 5.

## 1. Find held payments — every day

Run this command once a day, with or without an alert. Alerts ("Stranded
capture held", "held capture without refund") go to `ALERT_RECIPIENTS`, but not
every case sends one and they stop after 24 hours. This list keeps showing an
order until it is refunded:

```sh
docker compose exec backend python manage.py shell -c 'from orders.models import Order; [print(o.id, o.order_number, o.status, o.payment_status, o.total_amount, o.razorpay_payment_id) for o in Order.objects.filter(held_for_refund_at__isnull=False).exclude(payment_status="refunded")]'
```

In the admin order list a held order has "Paid at" filled in while its status is
still `pending` or `cancelled`.

A "was paid twice" mail names both payments: refund the extra one on the
dashboard (step 5).

## 2. Check the gateway dashboard first

Search for the order's "Razorpay payment id". Do this before every refund and
every retry.

- Captured, with no refund: go to step 3.
- Already refunded in full, or a refund is in progress: **do not refund again**.
  Go to step 4. The store records a dashboard refund from the `refund.processed`
  webhook; if it does not, escalate.
- Refunded in part: the store learns of it from the same webhook. Until Admin →
  Refunds shows it, the gateway refuses a full refund from the admin (`failed` /
  `provider_refused`). Wait for it, then do step 3 with the amount blank, which
  refunds the rest. If it does not appear, escalate.

## 3. Refund in the admin

`finance` or `admin`: Orders → tick that one order → "Issue a refund for the
selected order" → leave the amount blank (the whole balance), give a reason,
submit **once**. Do not refund on the dashboard as well. The order holds no
stock and used no coupon, so there is nothing else to correct.

## 4. Confirm the store recorded it

`finance` or `admin`:

- The order is gone from the step 1 list. "Refunded at" alone is not proof: a
  partial refund fills it too.
- Admin → Refunds shows the refund as `Processed`, with the same gateway refund
  id as the dashboard. `Pending` with that id is not paid yet: see below.

Then, for a `pending` order, `support` or `admin` ticks it and runs "Cancel
selected (unpaid only)" to take it out of the queue.

### A refund that is pending

A `pending` row with a gateway refund id is on its way: the gateway holds it and
has not decided. Do not refund again. Its amount is reserved, nothing sends it
again, and the `refund.processed` / `refund.failed` webhooks or the five-minute
sweep settle it. Until then the order does not show as refunded and no credit
note or refund mail goes out. A return or refund request can be approved
meanwhile. If the pending and processed refunds cover the whole order, nothing
ships and no courier pickup is booked unless the refund fails.

If it fails the row reads `failed` / `gateway_failed`, `ALERT_RECIPIENTS` are
told, and the amount can be refunded again: repeat step 3. An approved return or
refund request is not paid by the failed refund; one still waiting for approval
cannot use it, so reject it and refund from the order.

A "the gateway has not confirmed" mail means the store cannot read the status.
Check the gateway is reachable and that your adapter's `fetch_refund` returns
`processed`, `failed` or `pending`; the next sweep then settles it.

If the gateway says it has no refund with that id, and its dashboard shows no
money paid for it, close the attempt (`ID` is the refund row's number, in the
mail):

```sh
docker compose exec backend python manage.py reconcile_refund_attempts --refund ID --no-money-moved
```

Its amount can then be refunded again with a new refund. The command refuses on
an error or a timeout (run it again later) and for a refund the gateway still
knows (the sweep settles that one).

### The refund did not go through

Read the refund rows, replacing `ORDER_ID` with the number from step 1:

```sh
docker compose exec backend python manage.py shell -c 'from orders.models import Refund; print(*Refund.objects.filter(order_id=ORDER_ID).values_list("id", "amount", "status", "failure_code", "gateway_refund_id"), sep="\n")'
```

Check the dashboard again (step 2), then:

- `failed` / `provider_refused`: no money moved. Fix the cause shown in the log
  (for example gateway balance, or a partial refund as in step 2) and repeat
  step 3.
- `pending` with no gateway refund id, or `failed` / `reconcile_required`: the
  outcome is not known yet and
  the store blocks a second refund. A sweep every five minutes marks a lapsed
  attempt `reconcile_required`, settles it if the gateway has since notified the
  store and lists that refund as this attempt's, and mails `ALERT_RECIPIENTS`
  what is left. An automatic (held-capture) refund also retries by itself, once
  the gateway's refund list can show what the attempt did; until then it stays
  `failed` / `reconcile_required`, where you can record it by hand. It resends
  one whose last send went unanswered about 20 minutes after that send; in the
  10 minutes before that the row is `failed` and can be recorded by hand. If a
  row stays `pending` past 15 minutes, the worker or beat is down: start it, or
  run the sweep yourself:

  ```sh
  docker compose exec backend python manage.py sweep_refund_reservations
  ```

  Then ask the gateway (the first command writes nothing):

  ```sh
  docker compose exec backend python manage.py reconcile_refund_attempts --order ORDER_ID --dry-run
  docker compose exec backend python manage.py reconcile_refund_attempts --order ORDER_ID
  ```

  Act on what the second one prints:

  | It says | Do |
  |---|---|
  | `adopted gateway refund` | the money moved and is now recorded: step 4 |
  | `verified absent at the gateway` | no money moved: repeat step 3, unless Admin → Refunds already shows the money as `Processed` |
  | `younger than the absence grace window` | wait two minutes, run it again |
  | `gateway refund listing failed` | run it again later; if your gateway adapter cannot list refunds, record it by hand |
  | `operator review` | record it by hand |

  If the order is gone from the step 1 list, nothing more is needed.

### Recording a refund by hand

Open the payment on the gateway dashboard. `ID` is the refund row's number (the
first column above). The refund the store asked for carries the note
`refund_attempt = refund-ID-order-ORDER_ID`, if your gateway shows notes.

- The dashboard shows this attempt's refund as processed:

  ```sh
  docker compose exec backend python manage.py reconcile_refund_attempts --refund ID --done GATEWAY_REFUND_ID
  ```

  Then step 4.
- The dashboard shows no refund for this attempt, or shows it `failed` and no
  money left your account:

  ```sh
  docker compose exec backend python manage.py reconcile_refund_attempts --refund ID --no-money-moved
  ```

  This closes the attempt for good: nothing sends it again, and its
  `Idempotency-Key` is refused. If the money is still owed, repeat step 3, which
  makes a new refund. The command refuses while the
  gateway shows the refund as not failed, or cannot be asked. Razorpay does not
  document `failed` as final: if in doubt, ask Razorpay first.

  A return or refund request whose attempt was closed cannot pay it. Reject a
  return, and have the customer file a new one: approving it makes a new refund,
  and the goods have an open return to be received against. If the return window
  has closed, or for a refund request, reject it and refund from the order.
- It is still in progress: wait.
- You cannot tell which: do not refund again; escalate.

## 5. The gateway has money but the store does not show the order as paid

Do not refund yet. With the worker and beat running and maintenance mode off,
the store applies a capture by itself, usually within about an hour; a large
backlog can delay it. To run it
now:

```sh
docker compose exec backend python manage.py heal_stranded_captures
```

Then start again at step 1. If the order still is not paid, escalate.

Only for money the store will never attach to an order, refund that **payment**
in full on the dashboard:

- wrong amount or currency for its order: first `support` or `admin` cancels the
  unpaid order in the admin (if the admin refuses, wait);
- no order in this store (check the account is not shared with another store);
- a second captured payment for an order already paid: refund the one that is
  *not* the order's "Razorpay payment id".

The store keeps no refund record for these, so a "refund mismatch" mail saying
"has no local refund row" can repeat for up to 24 hours. Note the payment and
refund ids in your ticket.
