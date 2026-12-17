import { test } from "node:test";
import assert from "node:assert/strict";
import { sandboxPreview } from "../src/sandbox-preview.ts";
import type { Change } from "../src/one-change.ts";

const expected: Change = {
  pr: 123,
  parent: "1".repeat(40),
  head: "2".repeat(40),
  policy: "a".repeat(64),
};

const output = {
  root: "b".repeat(64),
  snapshot: "c".repeat(64),
};

function message(version: unknown = 1, change: Change = expected) {
  return { change, version };
}

test("builds one configured fixture and rechecks the pinned PR", async () => {
  const reads: number[] = [];
  let builds = 0;
  const run = sandboxPreview(
    expected,
    async (pr) => {
      reads.push(pr);
      return expected;
    },
    async () => {
      builds++;
      return output;
    },
  );

  assert.deepEqual(await run(message()), output);
  assert.deepEqual(reads, [expected.pr, expected.pr]);
  assert.equal(builds, 1);
});

test("queue versions are advisory and identical redeliveries use the cache", async () => {
  let builds = 0;
  let reads = 0;
  const run = sandboxPreview(
    expected,
    async () => {
      reads++;
      return expected;
    },
    async () => {
      builds++;
      return output;
    },
  );

  assert.deepEqual(await run(message(1)), output);
  assert.deepEqual(await run(message(7)), output);
  assert.equal(reads, 3);
  assert.equal(builds, 1);
});

test("rejects a message that does not name the configured fixture", async () => {
  let reads = 0;
  let builds = 0;
  const run = sandboxPreview(
    expected,
    async () => {
      reads++;
      return expected;
    },
    async () => {
      builds++;
      return output;
    },
  );

  const mismatches: Change[] = [
    { ...expected, pr: 124 },
    { ...expected, head: "3".repeat(40) },
    { ...expected, parent: "3".repeat(40) },
    { ...expected, policy: "b".repeat(64) },
  ];
  for (const change of mismatches) {
    await assert.rejects(run(message(1, change)), /sandbox preview mismatch/);
  }
  assert.equal(reads, 0);
  assert.equal(builds, 0);
});

test("rejects a malformed or non-positive queue version", async () => {
  let builds = 0;
  const run = sandboxPreview(
    expected,
    async () => expected,
    async () => {
      builds++;
      return output;
    },
  );

  for (const version of [0, 1.5, Number.NaN, "1", null]) {
    await assert.rejects(run(message(version)));
  }
  assert.equal(builds, 0);
});

test("rejects a stale PR before or after the build", async () => {
  let buildCalls = 0;
  const staleBefore = sandboxPreview(
    expected,
    async () => null,
    async () => {
      buildCalls++;
      return output;
    },
  );
  await assert.rejects(staleBefore(message()), /stale sandbox preview/);
  assert.equal(buildCalls, 0);

  let reads = 0;
  const staleAfter = sandboxPreview(
    expected,
    async () => (++reads === 1 ? expected : null),
    async () => {
      buildCalls++;
      return output;
    },
  );
  await assert.rejects(staleAfter(message()), /stale sandbox preview/);
  assert.equal(reads, 2);
  assert.equal(buildCalls, 1);
});
