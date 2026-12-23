import { apiFetch } from "./api";
import type { Product, ProductPage } from "./types";

export function fetchProductsPage(
  params: URLSearchParams,
): Promise<ProductPage> {
  return apiFetch<ProductPage>(`/api/v1/store/products/?${params.toString()}`, {
    revalidate: 60,
  });
}

export function fetchProduct(slug: string): Promise<Product> {
  return apiFetch<Product>(`/api/v1/store/products/${slug}/`, { revalidate: 60 });
}

/** One armed preference on one product. */
export interface RestockPreference {
  product_id: number;
  slug: string;
  active: boolean;
}

export interface RestockOptIn {
  /**
   * True for the authed 201 and the guest 202; false only for the authed 200
   * re-arm of an existing preference.
   */
  created: boolean;
  preference: RestockPreference;
}

/**
 * Authed: 201 first opt-in, 200 re-arm. Guest: one uniform 202 whatever the
 * input (zero oracle). The body is identical across all three 2xx codes, so
 * `onStatus` captures which one answered. 4xx messages are the server's.
 */
export async function restockSubscribe(
  slug: string,
  email: string,
): Promise<RestockOptIn> {
  let status = 0;
  const preference = await apiFetch<RestockPreference>(
    `/api/v1/store/products/${slug}/restock-notifications/`,
    {
      method: "POST",
      body: { email },
      auth: true,
      onStatus: (code) => {
        status = code;
      },
    },
  );
  return { created: status === 201 || status === 202, preference };
}

/**
 * Uniform 200 whether or not a preference existed. Authenticated-only: a
 * guest DELETE stays 401 because opt-out is scoped to request.user.
 */
export function restockUnsubscribe(slug: string): Promise<{ active: boolean }> {
  return apiFetch<{ active: boolean }>(
    `/api/v1/store/products/${slug}/restock-notifications/`,
    { method: "DELETE", auth: true },
  );
}
