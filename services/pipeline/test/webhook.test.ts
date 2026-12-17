import { test } from "node:test";
import assert from "node:assert/strict";
import { webhook, type Delivery } from "../src/webhook.ts";

const SECRET = "test-webhook-secret";
const REPOSITORY_ID = "907";
const DELIVERY_ID = "123e4567-e89b-12d3-a456-426614174000";
const encoder = new TextEncoder();

type RequestOptions = {
  body: string | Uint8Array | null;
  path?: string;
  method?: string;
  event?: string;
  delivery?: string;
  secret?: string;
  signature?: string;
  streamBody?: boolean;
};

type PayloadOptions = {
  action?: string;
  draft?: boolean;
  number?: unknown;
  pullRequestNumber?: unknown;
  repositoryId?: unknown;
};

function env(secret = SECRET, repositoryId = REPOSITORY_ID) {
  return { GITHUB_WEBHOOK_SECRET: secret, GITHUB_REPOSITORY_ID: repositoryId };
}

function payload(options: PayloadOptions = {}): string {
  return JSON.stringify({
    action: options.action ?? "closed",
    number: options.number ?? 123,
    pull_request: {
      number: options.pullRequestNumber ?? 123,
      draft: options.draft ?? true,
    },
    repository: { id: options.repositoryId ?? 907 },
  });
}

function bytes(body: string | Uint8Array): Uint8Array {
  return typeof body === "string" ? encoder.encode(body) : body;
}

function toHex(value: Uint8Array): string {
  return Array.from(value, (byte) => byte.toString(16).padStart(2, "0")).join(
    "",
  );
}

async function sign(body: Uint8Array, secret = SECRET): Promise<string> {
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  return `sha256=${toHex(new Uint8Array(await crypto.subtle.sign("HMAC", key, body)))}`;
}

async function digest(body: string | Uint8Array): Promise<string> {
  return toHex(
    new Uint8Array(await crypto.subtle.digest("SHA-256", bytes(body))),
  );
}

function streamFrom(body: Uint8Array): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(body);
      controller.close();
    },
  });
}

async function makeRequest(options: RequestOptions): Promise<Request> {
  const body = options.body === null ? null : bytes(options.body);
  const signature =
    options.signature ??
    (body === null ? "" : await sign(body, options.secret));
  return new Request(`https://worker.test${options.path ?? "/github"}`, {
    method: options.method ?? "POST",
    headers: {
      "content-type": "application/json",
      "x-github-event": options.event ?? "pull_request",
      "x-github-delivery": options.delivery ?? DELIVERY_ID,
      "x-hub-signature-256": signature,
    },
    body: options.streamBody && body !== null ? streamFrom(body) : body,
    ...(options.streamBody ? { duplex: "half" } : {}),
  });
}

test("accepts a signed pull request, including closed drafts", async () => {
  const body = payload({ action: "closed", draft: true });
  const received: Delivery[] = [];
  const response = await webhook(
    await makeRequest({ body }),
    env(),
    async (event) => {
      received.push(event);
    },
  );

  assert.equal(response.status, 202);
  assert.deepEqual(received, [
    { pr: 123, id: DELIVERY_ID, digest: await digest(body) },
  ]);
});

test("returns 503 when delivery processing fails", async () => {
  let calls = 0;
  const response = await webhook(
    await makeRequest({ body: payload() }),
    env(),
    async () => {
      calls++;
      throw new Error("callback failed");
    },
  );

  assert.equal(response.status, 503);
  assert.equal(calls, 1);
});

test("ignores authenticated ping and other event types", async () => {
  let calls = 0;
  for (const event of ["ping", "status"]) {
    const response = await webhook(
      await makeRequest({ body: payload(), event }),
      env(),
      async () => {
        calls++;
      },
    );
    assert.equal(response.status, 204);
  }
  assert.equal(calls, 0);
});

test("rejects forged signatures and malformed deliveries", async () => {
  const cases: Array<{ request: Request; status: number }> = [
    {
      request: await makeRequest({
        body: payload(),
        signature: "sha256=" + "0".repeat(64),
      }),
      status: 401,
    },
    {
      request: await makeRequest({
        body: payload(),
        delivery: "not-a-uuid",
      }),
      status: 400,
    },
    {
      request: await makeRequest({ body: "{invalid" }),
      status: 400,
    },
    {
      request: await makeRequest({
        body: payload({ repositoryId: 908 }),
      }),
      status: 400,
    },
    {
      request: await makeRequest({
        body: payload({ number: 123, pullRequestNumber: 124 }),
      }),
      status: 400,
    },
  ];

  for (const { request, status } of cases) {
    let calls = 0;
    assert.equal(
      (
        await webhook(request, env(), async () => {
          calls++;
        })
      ).status,
      status,
    );
    assert.equal(calls, 0);
  }
});

test("enforces the route, method, and required environment", async () => {
  const cases: Array<{
    request: Request;
    environment: ReturnType<typeof env>;
    status: number;
  }> = [
    {
      request: await makeRequest({ body: payload(), path: "/other" }),
      environment: env(),
      status: 404,
    },
    {
      request: await makeRequest({
        body: null,
        method: "GET",
      }),
      environment: env(),
      status: 405,
    },
    {
      request: await makeRequest({ body: payload() }),
      environment: env(""),
      status: 500,
    },
    {
      request: await makeRequest({ body: payload() }),
      environment: env(SECRET, "0"),
      status: 500,
    },
    {
      request: await makeRequest({ body: payload() }),
      environment: env(SECRET, "907.0"),
      status: 500,
    },
  ];

  for (const { request, environment, status } of cases) {
    let calls = 0;
    assert.equal(
      (
        await webhook(request, environment, async () => {
          calls++;
        })
      ).status,
      status,
    );
    assert.equal(calls, 0);
  }
});

test("caps a streamed body at one mebibyte", async () => {
  const body = new Uint8Array(1_048_577);
  let calls = 0;
  const response = await webhook(
    await makeRequest({ body, streamBody: true }),
    env(),
    async () => {
      calls++;
    },
  );

  assert.equal(response.status, 413);
  assert.equal(calls, 0);
});
