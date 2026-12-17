import { z } from "zod";

const REQUEST_TIMEOUT_MS = 10_000;
const ID = /^[0-9a-f]{32}$/;

export type PullPreviewConfig = {
  account: string;
  queue: string;
  token: string;
};

const configSchema = z.object({
  account: z.string().regex(ID),
  queue: z.string().regex(ID),
  token: z.string().regex(/^\S+$/),
});
// Cloudflare makes the result and both counts optional. Any reported
// counts must agree with our single acknowledgement and empty retry list.
const acknowledgement = z
  .object({
    ackCount: z.literal(1).optional(),
    retryCount: z.literal(0).optional(),
  })
  .optional();

const batch = z.object({
  messages: z
    .array(
      z.object({
        id: z.string().regex(ID),
        // The lease is an opaque value, not the queue or message ID.
        lease_id: z.string().refine((value) => value.trim().length > 0),
        body: z.string().min(1),
      }),
    )
    .max(1),
});

export async function pullPreview(
  config: PullPreviewConfig,
  consume: (body: unknown) => Promise<void>,
  request: typeof fetch = fetch,
): Promise<boolean> {
  if (!configSchema.safeParse(config).success)
    throw new Error("invalid queue configuration");
  const base = `https://api.cloudflare.com/client/v4/accounts/${config.account}/queues/${config.queue}/messages`;
  async function post(action: "pull" | "ack", body: unknown) {
    let response: Response;
    try {
      response = await request(base + "/" + action, {
        method: "POST",
        headers: {
          Authorization: "Bearer " + config.token,
          "Content-Type": "application/json",
        },
        body: JSON.stringify(body),
        redirect: "manual",
        signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
      });
    } catch {
      throw new Error(`queue ${action} interrupted`);
    }
    if (!response.ok)
      throw new Error(`queue ${action} failed with status ${response.status}`);
    const reply = (await response.json().catch(() => null)) as {
      success?: unknown;
      result?: unknown;
    } | null;
    if (reply?.success !== true)
      throw new Error(`queue ${action} was not successful`);
    return reply.result;
  }

  const pulled = batch.safeParse(
    await post("pull", { batch_size: 1, visibility_timeout_ms: 60000 }),
  );
  if (!pulled.success) throw new Error("malformed queue pull response");
  const [message] = pulled.data.messages;
  if (!message) return false;
  let body: unknown;
  try {
    // The sandbox returned raw JSON. Older HTTP pull responses can be base64.
    const raw = message.body.trimStart();
    body = JSON.parse(
      raw.startsWith("{")
        ? raw
        : Buffer.from(z.base64().parse(raw), "base64").toString("utf8"),
    );
  } catch {
    throw new Error("invalid queue message body");
  }
  await consume(body);
  const ack = await post("ack", {
    acks: [{ lease_id: message.lease_id }],
    retries: [],
  });
  if (!acknowledgement.safeParse(ack).success)
    throw new Error("queue did not acknowledge the preview");
  return true;
}
