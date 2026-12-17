export type Delivery = {
  pr: number;
  id: string;
  digest: string;
};

const MAX_BODY_BYTES = 1_048_576;
const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const POSITIVE_ID_PATTERN = /^[1-9][0-9]*$/;
const SIGNATURE_PATTERN = /^sha256=[0-9a-f]{64}$/;

class BodyTooLargeError extends Error {}

function statusResponse(status: number): Response {
  return new Response(null, { status });
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isPositiveId(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

function hexToBytes(value: string): Uint8Array {
  const bytes = new Uint8Array(value.length / 2);
  for (let index = 0; index < bytes.length; index++) {
    bytes[index] = Number.parseInt(value.slice(index * 2, index * 2 + 2), 16);
  }
  return bytes;
}

async function verifySignature(
  body: Uint8Array,
  signature: string,
  secret: string,
): Promise<boolean> {
  if (!SIGNATURE_PATTERN.test(signature)) return false;

  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["verify"],
  );

  return crypto.subtle.verify(
    "HMAC",
    key,
    hexToBytes(signature.slice("sha256=".length)),
    body,
  );
}

async function readBody(
  stream: ReadableStream<Uint8Array> | null,
): Promise<Uint8Array> {
  if (stream === null) return new Uint8Array(0);

  const reader = stream.getReader();
  const chunks: Uint8Array[] = [];
  let byteLength = 0;

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;

    const chunk = value as Uint8Array;
    if (byteLength + chunk.byteLength > MAX_BODY_BYTES) {
      await reader.cancel().catch(() => undefined);
      throw new BodyTooLargeError();
    }

    chunks.push(chunk.slice());
    byteLength += chunk.byteLength;
  }

  const body = new Uint8Array(byteLength);
  let offset = 0;
  for (const chunk of chunks) {
    body.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return body;
}

function toHex(bytes: Uint8Array): string {
  let value = "";
  for (const byte of bytes) {
    value += byte.toString(16).padStart(2, "0");
  }
  return value;
}

export async function webhook(
  request: Request,
  env: {
    GITHUB_WEBHOOK_SECRET: string;
    GITHUB_REPOSITORY_ID: string;
  },
  receive: (event: Delivery) => Promise<void>,
): Promise<Response> {
  if (new URL(request.url).pathname !== "/github") {
    return statusResponse(404);
  }
  if (request.method !== "POST") return statusResponse(405);
  if (
    typeof env.GITHUB_WEBHOOK_SECRET !== "string" ||
    env.GITHUB_WEBHOOK_SECRET === ""
  ) {
    return statusResponse(500);
  }
  if (
    typeof env.GITHUB_REPOSITORY_ID !== "string" ||
    !POSITIVE_ID_PATTERN.test(env.GITHUB_REPOSITORY_ID)
  ) {
    return statusResponse(500);
  }

  const deliveryId = request.headers.get("x-github-delivery");
  if (deliveryId === null || !UUID_PATTERN.test(deliveryId)) {
    return statusResponse(400);
  }

  let body: Uint8Array;
  try {
    body = await readBody(request.body);
  } catch (error) {
    if (error instanceof BodyTooLargeError) return statusResponse(413);
    return statusResponse(400);
  }

  const signature = request.headers.get("x-hub-signature-256");
  const signatureIsValid =
    signature !== null &&
    (await verifySignature(body, signature, env.GITHUB_WEBHOOK_SECRET));
  if (!signatureIsValid) {
    return statusResponse(401);
  }

  if (request.headers.get("x-github-event") !== "pull_request") {
    return statusResponse(204);
  }

  let payload: unknown;
  try {
    payload = JSON.parse(
      new TextDecoder("utf-8", { fatal: true, ignoreBOM: false }).decode(body),
    );
  } catch {
    return statusResponse(400);
  }

  if (
    !isRecord(payload) ||
    !isRecord(payload.repository) ||
    !isPositiveId(payload.repository.id) ||
    String(payload.repository.id) !== env.GITHUB_REPOSITORY_ID ||
    !isRecord(payload.pull_request) ||
    !isPositiveId(payload.pull_request.number) ||
    !isPositiveId(payload.number) ||
    payload.number !== payload.pull_request.number
  ) {
    return statusResponse(400);
  }

  const digest = toHex(
    new Uint8Array(await crypto.subtle.digest("SHA-256", body)),
  );
  const delivery: Delivery = {
    pr: payload.number,
    id: deliveryId,
    digest,
  };

  try {
    await receive(delivery);
  } catch {
    return statusResponse(503);
  }
  return statusResponse(202);
}
