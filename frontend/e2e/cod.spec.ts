import { expect, test, type Page } from "@playwright/test";
import {
  API,
  CUSTOMER,
  apiLogin,
  fetchProduct,
  formatINR,
} from "./helpers";

/** Cash on delivery against the real backend: no gateway, so never gated. */

const ADDRESS = {
  full_name: "E2E Tester",
  phone: "9876543210",
  address: "1 Test Lane",
  city: "Mumbai",
  state: "Maharashtra",
  pincode: "400001",
};

async function cartLines(page: Page) {
  const res = await page.request.get(`${API}/api/v1/store/cart/`);
  return ((await res.json()) as { items?: unknown[] }).items ?? [];
}

test("signed in: choose COD, see the total, place one unpaid order", async ({
  page,
}) => {
  // A guest's basket, then the real sign-in door.
  await page.goto("/products/marj", { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "Add to cart" }).click();
  await expect(page.getByText("Added to cart")).toBeVisible();
  await page.goto("/login?next=/checkout");
  await page.getByLabel("Username").fill(CUSTOMER.username);
  await page.getByLabel("Password").fill(CUSTOMER.password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/checkout$/);
  await page.getByLabel("Full name", { exact: true }).fill(ADDRESS.full_name);
  await page.getByLabel("Email", { exact: true }).fill("e2e_customer@example.com");
  await page.getByLabel("Phone", { exact: true }).fill(ADDRESS.phone);
  await page.getByLabel("Address", { exact: true }).fill(ADDRESS.address);
  await page.getByLabel("City", { exact: true }).fill(ADDRESS.city);
  await page.getByLabel("State", { exact: true }).fill(ADDRESS.state);
  await page.getByLabel("Pincode", { exact: true }).fill(ADDRESS.pincode);
  await page.getByTestId("address-submit").click();

  // Keyboard only: the radios are a native group.
  await page.getByTestId("payment-method-online").focus();
  await page.keyboard.press("ArrowDown");
  await expect(
    page.getByRole("radio", { name: "Cash on delivery" }),
  ).toBeChecked();
  const quoted = await page.getByTestId("cod-amount").textContent();
  await page.screenshot({ path: "e2e/artifacts/cod-review.png", fullPage: true });

  const payments: string[] = [];
  page.on("request", (req) => {
    if (/orders\/payment|razorpay/.test(req.url())) payments.push(req.url());
  });
  await page.getByRole("button", { name: "Place order" }).dblclick();
  await expect(page).toHaveURL(/\/orders\/\d+$/);
  await expect(page.getByTestId("cod-due-banner")).toBeVisible();
  await page.reload();
  await expect(page.getByTestId("cod-due-banner")).toBeVisible();
  await page.screenshot({ path: "e2e/artifacts/cod-order.png", fullPage: true });

  const { access } = await apiLogin(page, CUSTOMER);
  const list = await page.request.get(`${API}/api/v1/store/orders/`, {
    headers: { Authorization: `Bearer ${access}` },
  });
  const { results } = await list.json();
  const id = Number(page.url().split("/").pop());
  const order = results[0];
  expect(order.id).toBe(id);
  expect(order.payment_method).toBe("cod");
  expect(order.payment_status).toBe("cod_pending");
  expect(order.paid_at).toBeNull();
  expect(quoted).toBe(
    `You'll pay ${formatINR(order.total_amount)} in cash on delivery`,
  );
  expect(await cartLines(page)).toHaveLength(0);
  expect(payments).toEqual([]);

  await page.goto("/orders");
  await expect(page.getByText("Payment: Due on delivery").first()).toBeVisible();
});

// The storefront sends anonymous visitors to /register, so a guest's COD order
// is only reachable through the API.
test("guest: COD through the API, with the storefront's quote", async ({
  page,
}) => {
  await page.goto("/checkout");
  await expect(page).toHaveURL(/\/register\?next=/);

  const prod = await fetchProduct(page, "marj");
  await page.request.get(`${API}/api/v1/store/cart/`);
  const csrf = (await page.context().cookies()).find((c) => c.name === "csrftoken");
  const headers = { "X-CSRFToken": csrf?.value ?? "" };
  await page.request.post(`${API}/api/v1/store/cart/`, {
    headers,
    data: { product_id: prod.id, quantity: 1 },
  });
  const estimate = await page.request.get(
    `${API}/api/v1/store/shipping/estimate/?state=${ADDRESS.state}&pincode=${ADDRESS.pincode}&cod=1`,
  );
  const { cod } = await estimate.json();

  const place = () =>
    page.request.post(`${API}/api/v1/store/orders/checkout/`, {
      headers: { ...headers, "Idempotency-Key": `e2e-cod-guest-${run}` },
      data: {
        ...ADDRESS,
        guest_email: "e2e_guest@example.com",
        payment_method: "cod",
      },
    });
  const run = Date.now();
  const first = await place();
  expect(first.status()).toBe(201);
  const order = await first.json();
  expect(order.payment_status).toBe("cod_pending");
  expect(order.total_amount).toBe(cod.total);
  const replay = await place();
  expect(replay.status()).toBe(200);
  expect((await replay.json()).id).toBe(order.id);
  expect(await cartLines(page)).toHaveLength(0);
});
