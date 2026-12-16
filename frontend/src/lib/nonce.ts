import { headers } from "next/headers";

/**
 * The per-request CSP nonce minted by `src/proxy.ts`.
 *
 * Next stamps its own framework scripts from the request's CSP header, but
 * inline scripts rendered by app code (JSON-LD) are ours: an enforcing policy
 * blocks them unless they carry the same nonce.
 */
export async function cspNonce(): Promise<string | undefined> {
  return (await headers()).get("x-nonce") ?? undefined;
}
