import assert from "node:assert/strict";
import { test } from "node:test";
import { previewBuilder, type BuildRequest } from "../src/preview-build.ts";

const policy = "a".repeat(64);
const parent = "0".repeat(40);
const head = "1".repeat(40);
const otherHead = "2".repeat(40);
const root = "3".repeat(64);
const snapshot = "4".repeat(64);

function request(overrides: Partial<BuildRequest["change"]> = {}) {
  return {
    version: 1,
    change: {
      pr: 1,
      head,
      parent,
      policy,
      ...overrides,
    },
  };
}

function output() {
  return { root, snapshot };
}

function shaFor(value: number) {
  return value.toString(16).padStart(40, "0");
}

test("builds the exact current request and exposes only root and snapshot", async () => {
  let currentCalls = 0;
  let buildCalls = 0;
  const receive = previewBuilder({
    current: async () => {
      currentCalls++;
      return request();
    },
    build: async (change) => {
      buildCalls++;
      assert.deepEqual(change, request().change);
      return {
        root,
        snapshot,
        rpm: "/must-not-leak.rpm",
      };
    },
  });

  assert.deepEqual(await receive(request()), { root, snapshot });
  assert.equal(currentCalls, 2);
  assert.equal(buildCalls, 1);
});

test("strictly rejects malformed queue messages", async () => {
  const receive = previewBuilder({
    current: async () => request(),
    build: async () => output(),
  });

  await assert.rejects(
    receive({
      version: 1,
      change: { ...request().change, extra: "not allowed" },
    }),
  );
  await assert.rejects(receive({ version: 0, change: request().change }));
  await assert.rejects(receive({ version: 1, change: null }));
});

test("requires the exact trusted request before building", async () => {
  for (const mismatch of [
    { version: 2 },
    { change: { pr: 2 } },
    { change: { head: otherHead } },
    { change: { parent: otherHead } },
    { change: { policy: "b".repeat(64) } },
  ]) {
    let buildCalls = 0;
    const trusted = request();
    if ("version" in mismatch) trusted.version = mismatch.version;
    if ("change" in mismatch) Object.assign(trusted.change, mismatch.change);

    const receive = previewBuilder({
      current: async () => trusted,
      build: async () => {
        buildCalls++;
        return output();
      },
    });
    assert.equal(await receive(request()), null);
    assert.equal(buildCalls, 0);
  }

  let buildCalls = 0;
  const receive = previewBuilder({
    current: async () => null,
    build: async () => {
      buildCalls++;
      return output();
    },
  });
  assert.equal(await receive(request()), null);
  assert.equal(buildCalls, 0);
});

test("a stale current state after building is not cached", async () => {
  let stale = false;
  let buildCalls = 0;
  const receive = previewBuilder({
    current: async () => (stale ? request({ head: otherHead }) : request()),
    build: async () => {
      stale = buildCalls === 0;
      buildCalls++;
      return output();
    },
  });

  assert.equal(await receive(request()), null);
  assert.equal(await receive(request()), null);
  assert.equal(buildCalls, 1);

  stale = false;
  assert.deepEqual(await receive(request()), output());
  assert.equal(buildCalls, 2);
});

test("a permanently failed build is retried on a later delivery", async () => {
  let fail = true;
  let buildCalls = 0;
  const receive = previewBuilder({
    current: async () => request(),
    build: async () => {
      buildCalls++;
      if (fail) throw new Error("build failed");
      return output();
    },
  });

  await assert.rejects(receive(request()), /build failed/);
  fail = false;
  assert.deepEqual(await receive(request()), output());
  assert.equal(buildCalls, 2);
});

test("concurrent identical requests share one build", async () => {
  let currentCalls = 0;
  let buildCalls = 0;
  const started = Promise.withResolvers<void>();
  const receive = previewBuilder({
    current: async () => {
      currentCalls++;
      return request();
    },
    build: async () => {
      buildCalls++;
      await started.promise;
      return output();
    },
  });

  const first = receive(request());
  await new Promise((resolve) => setImmediate(resolve));
  const second = receive(request());
  await new Promise((resolve) => setImmediate(resolve));
  started.resolve();

  assert.deepEqual(await Promise.all([first, second]), [output(), output()]);
  assert.equal(currentCalls, 2);
  assert.equal(buildCalls, 1);
});

test("a successful redelivery suppresses duplicate build work", async () => {
  let currentCalls = 0;
  let buildCalls = 0;
  const receive = previewBuilder({
    current: async () => {
      currentCalls++;
      return request();
    },
    build: async () => {
      buildCalls++;
      return output();
    },
  });

  await receive(request());
  assert.deepEqual(await receive(request()), output());
  assert.equal(currentCalls, 3);
  assert.equal(buildCalls, 1);
});

test("the process-local success cache is bounded", async () => {
  let buildCalls = 0;
  const requests = Array.from({ length: 65 }, (_, index) =>
    request({ pr: index + 1, head: shaFor(index + 1) }),
  );
  const receive = previewBuilder({
    current: async (pr) =>
      requests.find((candidate) => candidate.change.pr === pr) ?? null,
    build: async () => {
      buildCalls++;
      return output();
    },
  });

  for (const current of requests) await receive(current);
  const initialBuildCalls = buildCalls;
  await receive(requests[0]!);
  assert.equal(buildCalls, initialBuildCalls + 1);
});
