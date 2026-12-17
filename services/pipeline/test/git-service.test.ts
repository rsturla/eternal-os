import { test } from "node:test";
import assert from "node:assert/strict";
import { gitService, githubService } from "../src/git-service.ts";

const intent = {
  attempt: 1,
  parent: "a".repeat(40),
  tip: "b".repeat(40),
  heads: [{ pr: 1, head: "c".repeat(40) }],
  sendBefore: Date.now() + 60_000,
};

test("the private handler rejects malformed or expired requests before any I/O", async () => {
  const unexpected = async (): Promise<never> => assert.fail("unexpected I/O");
  const handle = gitService({ read: unexpected, push: unexpected }, unexpected);
  const push = (body: unknown) =>
    handle(
      new Request("https://git.internal/push", {
        method: "POST",
        body: JSON.stringify(body),
      }),
    );
  assert.equal((await push({ ...intent, branch: "other" })).status, 400);
  assert.equal((await push({ ...intent, heads: [] })).status, 400);
  const malformed = await handle(
    new Request("https://git.internal/push", {
      method: "POST",
      body: "{",
    }),
  );
  assert.equal(malformed.status, 400);
  assert.equal(await malformed.text(), "");
  assert.equal(
    await (await push({ ...intent, sendBefore: 1 })).json(),
    "expired",
  );
  assert.equal(
    (await handle(new Request("https://git.internal/push"))).status,
    405,
  );
});

test("a late approval cannot dispatch and preserves the staged batch", async (t) => {
  let now = intent.sendBefore - 1000;
  t.mock.method(Date, "now", () => now);
  const unexpected = async (): Promise<never> =>
    assert.fail("unexpected Git operation");
  const handle = gitService(
    { read: unexpected, push: unexpected },
    async () => {
      now = intent.sendBefore;
      return "approved";
    },
  );
  const reply = await handle(
    new Request("https://git.internal/push", {
      method: "POST",
      body: JSON.stringify(intent),
    }),
  );
  assert.equal(await reply.json(), "unavailable");
});

test("an expired credential skips the approval request", async (t) => {
  const request = t.mock.method(globalThis, "fetch", async () => {
    throw Error("unexpected request");
  });
  const handle = githubService(
    {
      gitDir: "/unused",
      branch: "main",
      repository: "fixture/repo",
      requiredChecks: [],
    },
    { token: "fixture", expiresAt: 1 },
  );
  const reply = await handle(
    new Request("https://git.internal/push", {
      method: "POST",
      body: JSON.stringify(intent),
    }),
  );
  assert.equal(await reply.json(), "unavailable");
  assert.equal(request.mock.callCount(), 0);
});

test("post-push verification only reads decisions for the frozen heads", async () => {
  const unexpected = async (): Promise<never> =>
    assert.fail("unexpected Git operation");
  const handler = gitService(
    { read: unexpected, push: unexpected },
    async (heads, deadline) => {
      assert.deepEqual(heads, intent.heads);
      assert.ok(deadline > Date.now());
      return "rejected";
    },
  );
  const verify = (body: unknown) =>
    handler(
      new Request("https://git.internal/verify", {
        method: "POST",
        body: JSON.stringify(body),
      }),
    );
  assert.equal((await verify(intent)).status, 400);
  assert.equal(
    await (await verify({ heads: intent.heads })).json(),
    "rejected",
  );
});
