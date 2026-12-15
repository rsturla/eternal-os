import { sha256Hex } from "../sha256";
import type { Bindings } from "../env";
import { parseRevision, type Revision } from "./pull-request";

export type Delivery = Revision & { delivery: string; body: string };
const maxBytes = 2 * 1024 * 1024;
const deliveryId = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

async function authenticate(
  request: Request,
  secret: string,
): Promise<ArrayBuffer | null> {
  const signature = request.headers.get("x-hub-signature-256") ?? "";
  if (!secret || !/^sha256=[0-9a-f]{64}$/.test(signature)) return null;
  const size = Number(request.headers.get("content-length"));
  if (!Number.isSafeInteger(size) || size <= 0 || size > maxBytes) return null;
  const bytes = await request.arrayBuffer();
  if (bytes.byteLength !== size) return null;
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["verify"],
  );
  const expected = Uint8Array.from(signature.slice(7).match(/../g) ?? [], (s) =>
    parseInt(s, 16),
  );
  return (await crypto.subtle.verify("HMAC", key, expected, bytes))
    ? bytes
    : null;
}

export async function webhook(
  request: Request,
  env: Bindings,
): Promise<Response> {
  const bytes = await authenticate(request, env.WEBHOOK_SECRET);
  if (!bytes) return Response.json({ result: "unauthorized" }, { status: 401 });
  const delivery = request.headers.get("x-github-delivery") ?? "";
  if (!deliveryId.test(delivery))
    return Response.json({ result: "invalid delivery" }, { status: 400 });
  const event = request.headers.get("x-github-event");
  if (event === "ping") return Response.json({ result: "pong" });
  if (event !== "pull_request")
    return Response.json({ result: "ignored" }, { status: 202 });
  let payload: unknown;
  try {
    payload = JSON.parse(
      new TextDecoder("utf-8", { fatal: true, ignoreBOM: false }).decode(bytes),
    );
  } catch {
    return Response.json({ result: "invalid payload" }, { status: 400 });
  }
  const revision = parseRevision(payload, env);
  if (!revision) return Response.json({ result: "ignored" }, { status: 202 });
  // GitHub signs the bytes, not the delivery header. Fence both replay keys.
  const body = await sha256Hex(bytes);
  const ledger = env.DELIVERIES.getByName(env.REPOSITORY_ID);
  const result = await ledger.observe({
    ...revision,
    delivery: delivery.toLowerCase(),
    body,
  });
  return observationResponse(result);
}

export function observationResponse(result: import("../deliveries").Outcome) {
  const status = {
    observed: 200,
    replan: 202,
    duplicate: 200,
    stale: 202,
    unavailable: 503,
    "rate-limited": 503,
  };
  return Response.json({ result }, { status: status[result] });
}
