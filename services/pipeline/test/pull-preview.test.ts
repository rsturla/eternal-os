import { test } from "node:test";
import assert from "node:assert/strict";
import { pullPreview } from "../src/pull-preview.ts";

const account = "a".repeat(32);
const queue = "b".repeat(32);
const messageId = "c".repeat(32);
const leaseId = "d".repeat(32);
const token = "queue_api_token";

function config(overrides: Record<string, unknown> = {}) {
  return { account, queue, token, ...overrides } as Parameters<
    typeof pullPreview
  >[0];
}

function message(body: unknown, overrides: Record<string, unknown> = {}) {
  return {
    id: messageId,
    lease_id: leaseId,
    body: Buffer.from(JSON.stringify(body), "utf8").toString("base64"),
    ...overrides,
  };
}

function success(result: unknown) {
  return { success: true, result };
}

type Call = { url: string; init: RequestInit | undefined };

function double(responses: Array<unknown | Response>) {
  const calls: Call[] = [];
  const request = (async (_input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(_input), init });
    const reply = responses[calls.length - 1];
    return reply instanceof Response
      ? reply
      : new Response(JSON.stringify(reply), { status: 200 });
  }) as unknown as typeof fetch;
  return { calls, request };
}

test("pulls, decodes, consumes, then acknowledges one preview", async () => {
  const body = { preview: true };
  const consumeCalls: unknown[] = [];
  const { calls, request } = double([
    success({ messages: [message(body)] }),
    success({ ackCount: 1, retryCount: 0 }),
  ]);

  assert.equal(
    await pullPreview(
      config(),
      async (decoded) => {
        consumeCalls.push(decoded);
      },
      request,
    ),
    true,
  );

  assert.deepEqual(consumeCalls, [body]);
  assert.equal(calls.length, 2);
  assert.equal(
    calls[0]?.url,
    `https://api.cloudflare.com/client/v4/accounts/${account}/queues/${queue}/messages/pull`,
  );
  assert.equal(
    calls[1]?.url,
    `https://api.cloudflare.com/client/v4/accounts/${account}/queues/${queue}/messages/ack`,
  );
  assert.equal(calls[0]?.init?.method, "POST");
  assert.equal(calls[0]?.init?.redirect, "manual");
  assert.ok(calls[0]?.init?.signal, "abort signal is missing");
  assert.deepEqual(JSON.parse(String(calls[0]?.init?.body)), {
    batch_size: 1,
    visibility_timeout_ms: 60_000,
  });
  assert.deepEqual(JSON.parse(String(calls[1]?.init?.body)), {
    acks: [{ lease_id: leaseId }],
    retries: [],
  });
  for (const call of calls) {
    assert.equal(
      new Headers(call.init?.headers).get("Authorization"),
      `Bearer ${token}`,
    );
  }
});

test("an empty queue makes only the pull request and returns false", async () => {
  const consumeCalls: unknown[] = [];
  const { calls, request } = double([success({ messages: [] })]);

  assert.equal(
    await pullPreview(
      config(),
      async (body) => {
        consumeCalls.push(body);
      },
      request,
    ),
    false,
  );
  assert.deepEqual(consumeCalls, []);
  assert.equal(calls.length, 1);
});

test("a consume failure prevents acknowledgement", async () => {
  const { calls, request } = double([
    success({ messages: [message({})] }),
    success({ acks: [] }),
  ]);

  await assert.rejects(
    pullPreview(
      config(),
      async () => {
        throw new Error("preview consumer failed");
      },
      request,
    ),
    /preview consumer failed/,
  );
  assert.equal(calls.length, 1);
});

test("rejects malformed envelopes, batches, messages, and bodies without retrying", async () => {
  const cases = [
    { success: false, result: { messages: [] } },
    { success: true },
    success(null),
    success({ messages: "invalid" }),
    success({ messages: [message({}), message({})] }),
    success({ messages: [{ id: messageId, lease_id: leaseId, body: 1 }] }),
    success({ messages: [{ id: "invalid", lease_id: leaseId, body: "" }] }),
    success({
      messages: [{ id: messageId, lease_id: "", body: "" }],
    }),
    success({ messages: [message({}, { body: "%%%not-json" })] }),
  ];

  for (const response of cases) {
    const { calls, request } = double([response, success({ acks: [] })]);
    await assert.rejects(
      pullPreview(config(), async () => {}, request),
      /invalid|malformed|unexpected|not successful|body/,
    );
    assert.equal(calls.length, 1);
  }
});

test("rejects an unsuccessful acknowledgement without retrying", async () => {
  const { calls, request } = double([
    success({ messages: [message({})] }),
    { success: false, result: { acks: [] } },
  ]);

  await assert.rejects(
    pullPreview(config(), async () => {}, request),
    /queue ack was not successful/,
  );
  assert.equal(calls.length, 2);
});

test("rejects invalid identifiers and credentials before requesting", async () => {
  const cases = [
    config({ account: "z".repeat(31) }),
    config({ account: "z".repeat(33) }),
    config({ queue: "z".repeat(31) }),
    config({ token: "" }),
    config({ token: "token with spaces" }),
  ];

  for (const invalidConfig of cases) {
    const { calls, request } = double([
      success({ messages: [] }),
      success({ acks: [] }),
    ]);
    await assert.rejects(
      pullPreview(invalidConfig, async () => {}, request),
      /invalid/,
    );
    assert.equal(calls.length, 0);
  }
});

test("request failures are reported generically and are not retried", async () => {
  let calls = 0;
  const request = (async () => {
    calls++;
    throw new TypeError(`network failure for ${token}`);
  }) as unknown as typeof fetch;

  await assert.rejects(
    pullPreview(config(), async () => {}, request),
    /queue pull interrupted/,
  );
  assert.equal(calls, 1);
});

test("non-success and redirect responses do not leak credentials or retry", async () => {
  let calls = 0;
  const request: typeof fetch = async (_input, init) => {
    calls++;
    assert.equal(init?.redirect, "manual");
    return Response.redirect("https://example.invalid/", 307);
  };

  await assert.rejects(
    pullPreview(config(), async () => {}, request),
    /queue pull failed with status 307/,
  );
  assert.equal(calls, 1);
});

test("accepts raw JSON from the sandbox and rejects an explicit zero acknowledgement", async () => {
  const raw = message({}, { body: '{"version":1}' });
  const { request } = double([
    success({ messages: [raw] }),
    success({ ackCount: 0 }),
  ]);
  let consumed = false;
  await assert.rejects(
    pullPreview(
      config(),
      async (body) => {
        assert.deepEqual(body, { version: 1 });
        consumed = true;
      },
      request,
    ),
    /did not acknowledge/,
  );
  assert.ok(consumed);
});

test("optional acknowledgement counts must match the requested operation", async () => {
  for (const reply of [
    { success: true },
    success({}),
    success({ ackCount: 1 }),
    success({ retryCount: 0 }),
  ]) {
    const { request } = double([success({ messages: [message({})] }), reply]);
    assert.equal(await pullPreview(config(), async () => {}, request), true);
  }
  for (const result of [
    null,
    [],
    "ok",
    { ackCount: "1" },
    { ackCount: 2 },
    { ackCount: 1, retryCount: 1 },
  ]) {
    const { request } = double([
      success({ messages: [message({})] }),
      success(result),
    ]);
    await assert.rejects(
      pullPreview(config(), async () => {}, request),
      /did not acknowledge/,
    );
  }
});
