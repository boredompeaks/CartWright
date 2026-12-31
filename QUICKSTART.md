# Quickstart: a paid test order on the core

From a clone to a paid order, with no storefront. You need what
[`INSTALL.md`](INSTALL.md) lists, `python3`, a browser, and your own gateway
(Razorpay) account in **test mode**.

## 1. Install

```bash
git clone https://github.com/boredompeaks/CartWright.git && cd CartWright
./scripts/init.sh
```

To install a release, `git checkout <tag>` first. The script starts a local-trial
store; follow the commands it prints to create the superuser and enrol MFA. See
[Install the core](INSTALL.md#install-the-core) for what it needs,
[Doing it by hand](INSTALL.md#doing-it-by-hand) for the manual steps, and
[A real deployment](INSTALL.md#a-real-deployment) before real orders.

## 2. Add a product

1. Sign in at `http://localhost:8000/admin/` and add a product: fill in its
   name, category and description.
2. Under "Variants", fill in one row: a name (for example `50 ml`) and a price.
   Save. A product cannot be saved without a variant.
3. In the product list, tick the product, choose "Adjust stock of selected
   products…" and press "Go". Keep "Add or remove", enter a quantity (for
   example 10), pick a reason and press "Apply adjustment".
4. Note the product's ID, which is in the address bar on its edit page.

## 3. Set the gateway test keys

In the gateway dashboard, in test mode, generate API keys and set payment
capture to **automatic**: the core accepts captured payments only. Then add the
keys:

```bash
cat >> .env <<EOF
RAZORPAY_KEY_ID=<rzp_test_...>
RAZORPAY_KEY_SECRET=<secret>
EOF
docker compose up -d
```

The webhook is not needed for this walk-through, because you verify the payment
yourself. It is [required before real orders](#before-real-orders).

## 4. Place and pay for an order

Run [A guest order](INTEGRATION.md#a-guest-order) with your product ID, keeping
the same shell. Set the API address in that shell first, with
`API=http://localhost:8000/api/v1`. The last call replies with
`razorpay_order_id`, `amount`, `currency` and `key_id`.

The core has no payment page. This throwaway one, outside the repository, opens
the gateway's checkout for that reply:

```bash
mkdir -p ../pay-test && cat > ../pay-test/index.html <<'EOF'
<!doctype html>
<pre id="out">Opening checkout...</pre>
<script src="https://checkout.razorpay.com/v1/checkout.js"></script>
<script>
const q = new URLSearchParams(location.search);
new Razorpay({
  key: q.get("key"), order_id: q.get("order"),
  amount: q.get("amount"), currency: q.get("currency"),
  handler: (r) => { document.getElementById("out").textContent = JSON.stringify(r, null, 2); },
}).open();
</script>
EOF
python3 -m http.server 3000 --bind 127.0.0.1 --directory ../pay-test
```

Open `http://localhost:3000/?key=<key_id>&order=<razorpay_order_id>&amount=<amount>&currency=<currency>`
and pay with one of the gateway's
[test cards](https://razorpay.com/docs/payments/payments/test-card-details/).
The page then shows three values.

In a second shell, from the repository root, send them to the core. `jar` and the
CSRF token come from the guest order:

```bash
API=http://localhost:8000/api/v1
CSRF=$(awk '$6=="csrftoken"{print $7}' jar)
curl -s -c jar -b jar -X POST $API/store/orders/payment/verify/ \
  -H "X-CSRFToken: $CSRF" -H "X-Guest-Order-Token: <guest_token>" \
  -H 'Content-Type: application/json' \
  -d '{"order_id":<id>,"razorpay_order_id":"<razorpay_order_id>","razorpay_payment_id":"<razorpay_payment_id>","razorpay_signature":"<razorpay_signature>"}'
```

## 5. Check it

```bash
curl -s $API/store/orders/guest/ -H "X-Guest-Order-Token: <guest_token>"
```

`status` is `confirmed` and `payment_status` is `captured`. The order is also in
the admin. Stop the page server with Ctrl-C. The `jar` file in the repository
root holds the guest session; delete it.

## Before real orders

- [ ] Your own `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD` and
      `TOTP_ENCRYPTION_KEY`, unique to this deployment and stored safely.
- [ ] A deployment `.env`, not the local trial one: on the server, from a fresh
      checkout (the script refuses a local-trial `.env`), run
      `./scripts/init.sh --production`, fill in `.env`, then run
      `bash scripts/release.sh`; see [A real deployment](INSTALL.md#a-real-deployment).
- [ ] Gateway live keys and automatic capture.
- [ ] **The payment webhook** (required), with `RAZORPAY_WEBHOOK_SECRET`:
      [Payments, before taking real orders](INTEGRATION.md#payments-before-taking-real-orders).
- [ ] A mail server (`EMAIL_HOST` and the related keys) and `ALERT_RECIPIENTS`.
      Without them registration fails and staff get no payment alerts.
- [ ] `SENTRY_DSN`; `release.sh` refuses a production install without it.
- [ ] TLS in front, your hosts and origins, `FRONTEND_URL`, and `NUM_PROXIES`
      equal to the number of proxies:
      [HTTPS](backend/docs/deploy-runbook.md#https-and-the-front-proxy)
      and [client IP](backend/docs/deploy-runbook.md#client-ip-behind-cloudflare).
- [ ] Scheduled backups copied off the server, and a restore drill you have run:
      [Back up and check the backup](INSTALL.md#back-up-and-check-the-backup) and
      [Backups](backend/docs/deploy-runbook.md#backups).
- [ ] Someone checks the [held-payments list](backend/docs/held-payments.md)
      **every day**.

## Try automatic refunds (test keys only)

`PAYMENT_HELD_CAPTURE_AUTO_REFUND` refunds a captured payment for an order the
store cannot fulfil. It is off by default, and this recipe does not change that
advice. You need the install above with the worker and scheduler running
(`docker compose ps`).

1. Turn it on and restart:

   ```bash
   echo PAYMENT_HELD_CAPTURE_AUTO_REFUND=true >> .env
   docker compose up -d
   ```

2. Give the product a stock of 1, then run step 4's guest order up to the
   payment call. Do not pay yet.
3. Sell out from under it: in the admin, "Adjust stock" the product by `-1`.
4. Pay in the test page (`python3 -m http.server` as above) and send the verify
   call. It answers `409`, because the order cannot be filled.
5. The worker makes the refund, so give it a minute, then check that, without
   further action:
   - the order reads `"payment_status": "refunded"` and `"status": "pending"`
     (step 5 above);
   - Admin → Refunds shows one refund of the full amount, `Processed`;
   - the gateway dashboard shows that one refund.
6. Send the same verify call again. It answers `400` (already processed) and
   there is still one refund.
7. Turn it off: remove the line from `.env`, then `docker compose up -d`.

To exercise the webhook too, the gateway needs to reach your install over public
HTTPS; set it up as in
[Payments](INTEGRATION.md#payments-before-taking-real-orders). If a refund does
not appear, follow [held payments](backend/docs/held-payments.md).
