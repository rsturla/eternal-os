import type { Bindings } from "./env";
import { verifyRunner } from "./github/oidc";
import { observationResponse } from "./github/webhook";
import { sha256Hex } from "./sha256";

// Only the selected deployment run can request a fresh read. No caller-supplied revision.
export async function reconcile(
  request: Request,
  env: Bindings,
): Promise<Response> {
  const target = env.RECONCILE?.match(/^([0-9a-f]{40}):([1-9][0-9]{0,9})$/);
  const sha = target?.[1];
  const number = Number(target?.[2]);
  if (!sha || env.SHADOW_CHECKS !== true)
    return new Response(null, { status: 404 });
  const jwt = request.headers
    .get("authorization")
    ?.match(/^Bearer ([\w.-]+)$/)?.[1];
  if (!jwt) return new Response(null, { status: 401 });
  let run: string;
  try {
    run = await verifyRunner(jwt, env, sha, `reconcile:${number}`);
  } catch {
    return new Response(null, { status: 403 });
  }
  const delivery = `reconcile:${run}:${number}`;
  const body = await sha256Hex(new TextEncoder().encode(delivery));
  const ledger = env.DELIVERIES.getByName(env.REPOSITORY_ID);
  return observationResponse(await ledger.observe({ number, delivery, body }));
}
