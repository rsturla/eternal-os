import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import { buildStore, rpmDigest, type BuildKey } from "../src/build-store.ts";
import { r2Builds } from "../src/r2-builds.ts";

const { privateKey, publicKey } = generateKeyPairSync("ed25519");
const env = {
  CLOUDFLARE_ACCOUNT_ID: "a".repeat(32),
  PREVIEW_R2_PRIMARY: "first",
  PREVIEW_R2_MIRROR: "second",
  PREVIEW_R2_ACCESS_KEY_ID: "dummy-id",
  PREVIEW_R2_SECRET_ACCESS_KEY: "dummy-secret",
};
const key: BuildKey = {
  repositoryId: "123",
  branch: "main",
  fixture: "a".repeat(40),
  tool: "b".repeat(64),
  change: {
    pr: 1,
    head: "c".repeat(40),
    parent: "d".repeat(40),
    policy: "e".repeat(64),
  },
};

async function setup(t: TestContext) {
  const dir = await mkdtemp(join(tmpdir(), "preview-r2-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const rpm = join(dir, "basesystem-12-2.eternal.noarch.rpm");
  const bytes = Buffer.from("verified rpm");
  await writeFile(rpm, bytes);
  const result = { rpm, root: "1".repeat(64), snapshot: rpmDigest(bytes) };
  const objects = new Map<string, string>();
  const state = { failMirror: false, calls: 0 };
  const request: typeof fetch = async (input) => {
    assert.ok(input instanceof Request);
    state.calls++;
    const url = new URL(input.url);
    assert.equal(
      url.origin,
      "https://" + env.CLOUDFLARE_ACCOUNT_ID + ".r2.cloudflarestorage.com",
    );
    assert.equal(url.search, "");
    assert.equal(input.redirect, "manual");
    assert.match(
      input.headers.get("authorization")!,
      /^AWS4-HMAC-SHA256 Credential=dummy-id\/\d+\/auto\/s3\/aws4_request/,
    );
    assert.match(
      url.pathname,
      /^\/(first|second)\/previews\/release-v2\/[a-f0-9]{64}\.json$/,
    );
    const bucket = url.pathname.split("/")[1]!;
    const prior = objects.get(bucket);
    if (input.method === "PUT") {
      assert.equal(input.headers.get("if-none-match"), "*");
      assert.match(input.headers.get("authorization")!, /if-none-match/);
      if (state.failMirror && bucket === "second")
        return new Response(null, { status: 503 });
      if (prior) return new Response(null, { status: 412 });
      const body = await input.text();
      assert.ok(!body.includes(dir) && !body.includes("dummy-"));
      objects.set(bucket, body);
      return new Response(null);
    }
    assert.equal(input.method, "GET");
    assert.equal(input.headers.get("accept-encoding"), "identity");
    return prior
      ? new Response(prior, {
          headers: { "content-length": String(Buffer.byteLength(prior)) },
        })
      : new Response(null, { status: 404 });
  };
  const replicas = r2Builds(env, request);
  const restore = () =>
    r2Builds(env, request).restore(key, result, publicKey, join(dir, "empty"));
  return { state, objects, replicas, restore, result, bytes, dir };
}

test("a partial upload cannot restore and identical redelivery completes it", async (t) => {
  const { state, objects, replicas, restore, result, bytes } = await setup(t);
  state.failMirror = true;
  await assert.rejects(
    replicas.replicate(key, result, privateKey),
    /write failed/,
  );
  assert.equal(objects.size, 1);
  await assert.rejects(restore(), /missing build replica/);
  state.failMirror = false;
  await replicas.replicate(key, result, privateKey);
  await replicas.replicate(key, result, privateKey);
  await rm(result.rpm);
  const saved = await restore();
  assert.deepEqual(await readFile(saved.rpm), bytes);
  objects.delete("first");
  await assert.rejects(restore(), /missing build replica/);
});

test("an existing primary prevents a conflicting mirror or overwrite", async (t) => {
  const { objects, replicas, result } = await setup(t);
  await replicas.replicate(key, result, privateKey);
  const original = objects.get("first");
  objects.delete("second");
  await assert.rejects(
    replicas.replicate(key, { ...result, root: "9".repeat(64) }, privateKey),
    /conflict/,
  );
  assert.equal(objects.get("first"), original);
  assert.equal(objects.has("second"), false);
});

test("even matching copies must match the pinned build and original receipt", async (t) => {
  const { objects, replicas, restore, result } = await setup(t);
  await replicas.replicate(key, result, privateKey);
  const original = JSON.parse(objects.get("first")!);
  objects.set("second", "bad");
  await assert.rejects(restore(), /disagree/);
  for (const patch of [
    { key: { ...key, branch: "other" } },
    { root: "9".repeat(64) },
    { rpm: "../bad.rpm" },
    { rpm: "basesystem-12-3.eternal.noarch.rpm" },
    { signature: undefined },
    { signature: Buffer.alloc(64).toString("base64") },
    { bytes: "YWJj" },
    { bytes: "YWJj", snapshot: rpmDigest(Buffer.from("abc")) },
  ]) {
    const altered = JSON.stringify({ ...original, ...patch });
    objects.set("first", altered);
    objects.set("second", altered);
    await assert.rejects(restore());
  }
});

test("misconfiguration, bad local bytes and redirects fail closed", async (t) => {
  const { result, replicas, state } = await setup(t);
  assert.throws(() => r2Builds({ ...env, PREVIEW_R2_MIRROR: "first" }));
  assert.throws(() => r2Builds({ ...env, CLOUDFLARE_ACCOUNT_ID: "invalid" }));
  assert.throws(() => r2Builds({ ...env, PREVIEW_R2_PRIMARY: "../other" }));
  await assert.rejects(
    replicas.replicate(
      key,
      { ...result, snapshot: "0".repeat(64) },
      privateKey,
    ),
    /digest mismatch/,
  );
  assert.equal(state.calls, 0);
  let calls = 0;
  const remote = r2Builds(env, async () => {
    calls++;
    return Response.redirect("https://example.com/");
  });
  await assert.rejects(
    remote.replicate(key, result, privateKey),
    /write failed/,
  );
  assert.equal(calls, 1);
});

test("a local entry with the same bytes cannot substitute a different filename", async (t) => {
  const { dir, result, replicas, restore, bytes } = await setup(t);
  await replicas.replicate(key, result, privateKey);
  const rpm = join(dir, "basesystem-12-9.eternal.noarch.rpm");
  await writeFile(rpm, bytes);
  await buildStore(join(dir, "empty")).save(key, { ...result, rpm });
  await assert.rejects(restore(), /conflict/);
});
