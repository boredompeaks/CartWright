import { expect, test, type Page } from "@playwright/test";
import {
  API,
  CUSTOMER,
  apiLogin,
  formatINR,
} from "./helpers";

/** Cash on delivery against the real backend: no gateway, so never gated.
 * The backend under test must run with COD_ENABLED=true (off by default). */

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

test("guest: COD in the storefront, order readable after a reload", async ({
  page,
}) => {
  await page.goto("/products/marj", { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "Add to cart" }).click();
  await expect(page.getByText("Added to cart")).toBeVisible();
  await page.goto("/checkout");
  await page.getByLabel("Full name", { exact: true }).fill(ADDRESS.full_name);
  await page.getByLabel("Email", { exact: true }).fill("e2e_guest@example.com");
  await page.getByLabel("Phone", { exact: true }).fill(ADDRESS.phone);
  await page.getByLabel("Address", { exact: true }).fill(ADDRESS.address);
  await page.getByLabel("City", { exact: true }).fill(ADDRESS.city);
  await page.getByLabel("State", { exact: true }).fill(ADDRESS.state);
  await page.getByLabel("Pincode", { exact: true }).fill(ADDRESS.pincode);
  await page.getByTestId("address-submit").click();
  await page.getByTestId("payment-method-cod").check();
  await expect(page.getByTestId("cod-amount")).toBeVisible();
  await page.getByRole("button", { name: "Place order" }).click();

  await expect(page).toHaveURL(/\/orders\/guest$/);
  await expect(page.getByTestId("cod-due-banner")).toBeVisible();
  await page.reload();
  await expect(page.getByTestId("cod-due-banner")).toBeVisible();
  expect(await cartLines(page)).toHaveLength(0);
});
