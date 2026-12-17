import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import {
  mkdir,
  mkdtemp,
  chmod,
  readFile,
  rm,
  writeFile,
} from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, dirname, isAbsolute, join } from "node:path";
import { test, type TestContext } from "node:test";
import { buildStore, type BuildKey } from "../src/build-store.ts";
import type { BuildResult, Change } from "../src/one-change.ts";

const rpmName = "basesystem-12-2.eternal.noarch.rpm";
const repositoryId = "907";
const branch = "release/12-2";
const change: Change = {
  pr: 123,
  head: "a".repeat(40),
  parent: "b".repeat(40),
  policy: "c".repeat(64),
};
const key: BuildKey = {
  repositoryId,
  branch,
  change,
  fixture: "d".repeat(40),
  tool: "e".repeat(64),
};

function digest(bytes: Uint8Array): string {
  return createHash("sha256").update(bytes).digest("hex");
}

async function workDirectory(t: TestContext): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), "build-store-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  return dir;
}

async function result(
  scratch: string,
  bytes: Uint8Array,
  root: string,
): Promise<{ result: BuildResult; bytes: Uint8Array }> {
  await mkdir(scratch, { recursive: true });
  const rpm = join(scratch, rpmName);
  await writeFile(rpm, bytes);
  return { result: { root, snapshot: digest(bytes), rpm }, bytes };
}

test("saves an entry and reconstructs it after scratch deletion", async (t) => {
  const dir = await workDirectory(t);
  const scratch = join(dir, "scratch");
  const bytes = new TextEncoder().encode("basesystem rpm\n");
  const built = await result(scratch, bytes, "1".repeat(64));
  const store = buildStore(join(dir, "store"));

  const stored = await store.save(key, built.result);
  assert.equal(stored.root, built.result.root);
  assert.equal(stored.snapshot, built.result.snapshot);
  assert.ok(isAbsolute(stored.rpm));
  assert.equal(basename(stored.rpm), rpmName);

  await rm(scratch, { recursive: true, force: true });
  const loaded = await store.load(key);
  assert.ok(loaded);
  assert.equal(loaded.root, built.result.root);
  assert.equal(loaded.snapshot, built.result.snapshot);
  assert.ok(isAbsolute(loaded.rpm));
  assert.equal(basename(loaded.rpm), rpmName);
  assert.equal(digest(await readFile(loaded.rpm)), digest(bytes));
});

test("misses entries for changed keys", async (t) => {
  const dir = await workDirectory(t);
  const bytes = new TextEncoder().encode("cached rpm\n");
  const built = await result(join(dir, "scratch"), bytes, "2".repeat(64));
  const store = buildStore(join(dir, "store"));
  await store.save(key, built.result);

  const changedKeys: BuildKey[] = [
    { ...key, repositoryId: "908" },
    { ...key, branch: "release/12-3" },
    { ...key, change: { ...change, pr: 124 } },
    { ...key, change: { ...change, head: "f".repeat(40) } },
    { ...key, change: { ...change, parent: "f".repeat(40) } },
    { ...key, change: { ...change, policy: "f".repeat(64) } },
    { ...key, fixture: "f".repeat(40) },
    { ...key, tool: "f".repeat(64) },
  ];
  for (const changedKey of changedKeys) {
    assert.equal(await store.load(changedKey), null);
  }
});

test("rejects conflicting writes, including concurrent writes", async (t) => {
  const dir = await workDirectory(t);
  const first = await result(
    join(dir, "first"),
    new TextEncoder().encode("first rpm\n"),
    "3".repeat(64),
  );
  const second = await result(
    join(dir, "second"),
    new TextEncoder().encode("second rpm\n"),
    "4".repeat(64),
  );
  const store = buildStore(join(dir, "sequential"));
  const sequential = await store.save(key, first.result);
  await assert.rejects(store.save(key, second.result));
  assert.deepEqual(await store.load(key), sequential);

  const concurrentStore = buildStore(join(dir, "concurrent"));
  const outcomes = await Promise.allSettled([
    concurrentStore.save(key, first.result),
    concurrentStore.save(key, second.result),
  ]);
  const fulfilled = outcomes.filter(
    (outcome): outcome is PromiseFulfilledResult<BuildResult> =>
      outcome.status === "fulfilled",
  );
  const rejected = outcomes.filter(
    (outcome): outcome is PromiseRejectedResult =>
      outcome.status === "rejected",
  );
  assert.equal(fulfilled.length, 1);
  assert.equal(rejected.length, 1);
  assert.deepEqual(await concurrentStore.load(key), fulfilled[0]!.value);
});

test("rejects invalid key identities", async (t) => {
  const dir = await workDirectory(t);
  const bytes = new TextEncoder().encode("valid rpm\n");
  const built = await result(join(dir, "scratch"), bytes, "5".repeat(64));
  const store = buildStore(join(dir, "store"));
  const invalidKeys = [
    { ...key, repositoryId: "0" },
    { ...key, repositoryId: "-1" },
    { ...key, repositoryId: "1.2" },
    { ...key, repositoryId: "abc" },
    { ...key, fixture: "not-a-sha" },
    { ...key, tool: "not-a-sha256" },
    { ...key, change: { ...change, head: "not-a-sha" } },
    { ...key, change: { ...change, policy: "not-a-digest" } },
  ];
  for (const invalidKey of invalidKeys) {
    await assert.rejects(store.load(invalidKey));
    await assert.rejects(store.save(invalidKey, built.result));
  }
});

test("rejects a tampered or missing RPM", async (t) => {
  const dir = await workDirectory(t);
  const bytes = new TextEncoder().encode("stored rpm\n");
  const built = await result(join(dir, "scratch"), bytes, "6".repeat(64));
  const store = buildStore(join(dir, "store"));
  const stored = await store.save(key, built.result);

  await writeFile(stored.rpm, new Uint8Array([...bytes, 0]));
  await assert.rejects(store.load(key));
  await rm(stored.rpm, { force: true });
  await assert.rejects(store.load(key));
});

test("rejects a digest mismatch without leaving an entry", async (t) => {
  const dir = await workDirectory(t);
  const bytes = new TextEncoder().encode("mismatched rpm\n");
  const built = await result(join(dir, "scratch"), bytes, "7".repeat(64));
  const store = buildStore(join(dir, "store"));
  await assert.rejects(
    store.save(key, { ...built.result, snapshot: "0".repeat(64) }),
  );
  assert.equal(await store.load(key), null);
});

test("rejects a corrupt manifest", async (t) => {
  const dir = await workDirectory(t);
  const bytes = new TextEncoder().encode("manifest rpm\n");
  const built = await result(join(dir, "scratch"), bytes, "8".repeat(64));
  const store = buildStore(join(dir, "store"));
  const stored = await store.save(key, built.result);
  const path = join(dirname(stored.rpm), "manifest.json");
  const manifest = JSON.parse(await readFile(path, "utf8"));
  await writeFile(
    path,
    JSON.stringify({ ...manifest, key: { ...key, branch: "other" } }),
  );
  await assert.rejects(store.load(key), /key conflict/);
  await writeFile(path, JSON.stringify({ ...manifest, rpm: "../escape.rpm" }));
  await assert.rejects(store.load(key));
  await writeFile(path, "{");
  await assert.rejects(store.load(key));
  await rm(path);
  await assert.rejects(store.load(key));
});

test("requires an absolute private directory", async (t) => {
  assert.throws(() => buildStore("relative"), /absolute/);
  const dir = await workDirectory(t);
  await chmod(dir, 0o755);
  await assert.rejects(buildStore(dir).load(key), /private/);
});

test("concurrent identical saves converge on the same RPM", async (t) => {
  const dir = await workDirectory(t);
  const built = await result(
    join(dir, "scratch"),
    Buffer.from("rpm"),
    "1".repeat(64),
  );
  const store = buildStore(join(dir, "store"));
  const [first, second] = await Promise.all([
    store.save(key, built.result),
    store.save(key, built.result),
  ]);
  assert.deepEqual(first, second);
  assert.deepEqual(await store.load(key), first);
});
