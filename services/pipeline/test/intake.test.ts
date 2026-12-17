import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { previewBuilder } from "../src/preview-build.ts";
import { intakeRuntime, pullRequest } from "./intake-runtime.ts";

const parent = "1".repeat(40),
  first = "2".repeat(40),
  next = "3".repeat(40);

test("signed events refresh the current PR and replay cannot restore an old head", async (t) => {
  const storage = await mkdtemp(join(tmpdir(), "intake-"));
  t.after(() => rm(storage, { recursive: true, force: true }));
  const original = pullRequest(parent, first);
  let live = pullRequest(parent, next);
  let reads = 0;
  const read = async () => {
    reads++;
    return Response.json(live);
  };
  let runtime = await intakeRuntime(read, storage);
  t.after(() => runtime.dispose());
  assert.equal(await runtime.deliver(original, "wrong"), 401);
  assert.equal(await runtime.status(), null);
  assert.equal(reads, 0);
  assert.equal(await runtime.deliver(original), 202);
  const ready = await runtime.settled();
  assert.equal(ready.state, "ready");
  assert.deepEqual(ready.change, {
    pr: 1,
    head: next,
    parent,
    policy: "a".repeat(64),
  });
  assert.equal(reads, 1);
  await runtime.dispose();
  runtime = await intakeRuntime(read, storage);
  assert.equal(await runtime.deliver(original), 202);
  assert.deepEqual(await runtime.status(), ready);
  assert.equal(reads, 1);
  live = { ...live, state: "closed" };
  assert.equal(await runtime.deliver(live), 202);
  const closed = await runtime.settled();
  assert.equal(closed.state, "ignored");
  assert.equal(closed.change, null);
  assert.equal(reads, 2);
});

test(
  "a superseded read cannot restore a withdrawn preview",
  { timeout: 15000 },
  async (t) => {
    let started!: () => void;
    const reading = new Promise<void>((resolve) => {
      started = resolve;
    });
    let release!: () => void;
    const blocked = new Promise<void>((resolve) => {
      release = resolve;
    });
    const original = pullRequest(parent, first);
    const draft = { ...pullRequest(parent, next), draft: true };
    let reads = 0;
    const runtime = await intakeRuntime(async () => {
      if (++reads === 1) {
        started();
        await blocked;
        return Response.json(original);
      }
      return Response.json(draft);
    });
    t.after(() => runtime.dispose());
    try {
      assert.equal(await runtime.deliver(original), 202);
      await reading;
      assert.equal(await runtime.deliver(draft), 202);
      assert.equal((await runtime.status())?.change, null);
    } finally {
      release();
    }
    const result = await runtime.settled();
    assert.equal(result.state, "ignored");
    assert.equal(result.change, null);
    assert.equal(reads, 2);
  },
);

test("an unavailable GitHub read retries without another webhook", async (t) => {
  const current = pullRequest(parent, next);
  let reads = 0;
  const runtime = await intakeRuntime(async () =>
    ++reads === 1
      ? new Response(null, { status: 503 })
      : Response.json(current),
  );
  t.after(() => runtime.dispose());
  assert.equal(await runtime.deliver(current), 202);
  const result = await runtime.settled();
  assert.equal(result.change?.head, next);
  assert.equal(reads, 2);
});

test("an inaccessible PR fails closed until a new delivery", async (t) => {
  let reads = 0;
  const updated = pullRequest(parent, next);
  const runtime = await intakeRuntime(async () =>
    ++reads === 1
      ? new Response(null, { status: 401 })
      : Response.json(updated),
  );
  t.after(() => runtime.dispose());
  assert.equal(await runtime.deliver(pullRequest(parent, first)), 202);
  assert.deepEqual(await runtime.settled(), { state: "failed", change: null });
  assert.equal(reads, 1);
  assert.equal(await runtime.deliver(updated), 202);
  assert.equal((await runtime.settled()).change?.head, next);
});

test("a stranded preview fails closed after its deadline", async (t) => {
  let reads = 0;
  const runtime = await intakeRuntime(
    async () => {
      reads++;
      return Response.json(pullRequest(parent, first));
    },
    undefined,
    { expirePending: true },
  );
  t.after(() => runtime.dispose());
  assert.equal(await runtime.deliver(pullRequest(parent, first)), 202);
  assert.deepEqual(await runtime.settled(), { state: "failed", change: null });
  assert.equal(reads, 0);
});

test(
  "the queue receives only the current GitHub change and closing supersedes it",
  { timeout: 15000 },
  async (t) => {
    const live = pullRequest(parent, next);
    const delivered = Promise.withResolvers<unknown>();
    const runtime = await intakeRuntime(
      async () => Response.json(live),
      undefined,
      {
        consume: async (body) => delivered.resolve(body),
      },
    );
    t.after(() => runtime.dispose());
    assert.equal(await runtime.deliver(pullRequest(parent, first)), 202);
    const message = await delivered.promise;
    assert.deepEqual(message, {
      version: 1,
      change: { pr: 1, parent, head: next, policy: "a".repeat(64) },
    });
    assert.deepEqual(await runtime.current(1), message);
    live.state = "closed";
    assert.equal(await runtime.deliver(live), 202);
    assert.equal((await runtime.settled()).state, "ignored");
    assert.equal(await runtime.current(1), null);
  },
);

test(
  "queue send retries without another webhook or GitHub read",
  { timeout: 15000 },
  async (t) => {
    const live = pullRequest(parent, next);
    const delivered = Promise.withResolvers<unknown>();
    let reads = 0;
    const runtime = await intakeRuntime(
      async () => {
        reads++;
        return Response.json(live);
      },
      undefined,
      {
        failFirstSend: true,
        consume: async (body) => delivered.resolve(body),
      },
    );
    t.after(() => runtime.dispose());
    assert.equal(await runtime.deliver(live), 202);
    assert.deepEqual(await delivered.promise, await runtime.current(1));
    assert.equal(reads, 1);
  },
);

test(
  "closing a PR during a queued build discards the result",
  { timeout: 15000 },
  async (t) => {
    const live = pullRequest(parent, first);
    const started = Promise.withResolvers<void>();
    const finish = Promise.withResolvers<void>();
    const completed = Promise.withResolvers<unknown>();
    const runtime = await intakeRuntime(
      async () => Response.json(live),
      undefined,
      {
        consume: async (message) => {
          await consume(message).then(completed.resolve, completed.reject);
        },
      },
    );
    t.after(() => runtime.dispose());
    const consume = previewBuilder({
      current: runtime.current,
      build: async () => {
        started.resolve();
        await finish.promise;
        return { root: "a".repeat(64), snapshot: "b".repeat(64) };
      },
    });
    try {
      assert.equal(await runtime.deliver(live), 202);
      await started.promise;
      live.state = "closed";
      assert.equal(await runtime.deliver(live), 202);
      assert.equal((await runtime.settled()).state, "ignored");
    } finally {
      finish.resolve();
    }
    assert.equal(await completed.promise, null);
  },
);
