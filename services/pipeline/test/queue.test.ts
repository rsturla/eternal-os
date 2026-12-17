import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import assert from "node:assert/strict";
import { build } from "esbuild";
import { convertV4MiniflareOptions, Miniflare, Log, LogLevel } from "miniflare";
import { SignJWT, generateKeyPair, exportSPKI } from "jose";
import type { MergeQueue } from "../src/writer.ts";
import type { Admission, Candidate } from "../src/evidence.ts";

const scope = "test/eternal/main",
  policy = "a".repeat(64);
const base = "0".repeat(40);
const review = await generateKeyPair("ES256"),
  verifier = await generateKeyPair("ES256");
const bundle = await build({
  stdin: {
    contents: `
 import {MergeQueue} from './src/writer.ts'
 export {MergeQueue}
 // Only the test bundle exposes private object methods over HTTP.
 export default {async fetch(req,env){
 const [method,...args]=await req.json()
 try {
 const result=await env.QUEUE.getByName(env.SCOPE)[method](...args)
 return Response.json(result??null)
 }catch(e){return new Response(e.message,{status:409})}
 }}`,
    resolveDir: process.cwd(),
  },
  bundle: true,
  write: false,
  external: ["cloudflare:workers"],
  format: "esm",
  platform: "browser",
});
async function runtime(storage?: string, verifierKey = verifier.publicKey) {
  const mf = new Miniflare({
    ...convertV4MiniflareOptions({
      log: new Log(LogLevel.NONE),
      workers: [
        {
          name: "writer",
          modules: true,
          script: bundle.outputFiles[0]!.text,
          compatibilityDate: "2026-06-01",
          durableObjects: {
            QUEUE: { className: "MergeQueue", useSQLite: true },
          },
          r2Buckets: ["PRIMARY", "MIRROR"],
          bindings: {
            SCOPE: scope,
            POLICY: policy,
            REVIEW_KEY: await exportSPKI(review.publicKey),
            VERIFIER_KEY: await exportSPKI(verifierKey),
          },
        },
      ],
    }),
    ...(storage ? { resourcePersistencePath: storage } : {}),
  });
  type Methods = Pick<
    MergeQueue,
    | "status"
    | "initialize"
    | "propose"
    | "invalidate"
    | "accept"
    | "prepare"
    | "confirm"
  >;
  async function call<K extends keyof Methods>(
    method: K,
    ...args: Parameters<Methods[K]>
  ): Promise<Awaited<ReturnType<Methods[K]>>> {
    const res = await mf.dispatchFetch("https://local.test/", {
      method: "POST",
      body: JSON.stringify([method, ...args]),
    });
    if (!res.ok) throw new Error(await res.text());
    return (await res.json()) as Awaited<ReturnType<Methods[K]>>;
  }
  return { mf, call };
}
function proposed(n: number, parent = base) {
  const commit = String(n).repeat(40);
  return {
    parent,
    policy,
    commits: [commit],
    heads: [{ pr: n, head: commit }],
  };
}
function sign(
  admission: Admission,
  issuer: string,
  key: CryptoKey,
  expiry = "3m",
) {
  return new SignJWT({ admission })
    .setProtectedHeader({ alg: "ES256" })
    .setIssuer(issuer)
    .setAudience(scope)
    .setIssuedAt()
    .setExpirationTime(expiry)
    .sign(key);
}
async function proof(c: Candidate) {
  const data = { ...c, snapshot: "b".repeat(64), root: "c".repeat(64) };
  return {
    review: await sign(data, "review", review.privateKey),
    verification: await sign(data, "verifier", verifier.privateKey),
  };
}
test("parallel validation, ordered landing and uncertain push recovery", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize", base);
  const a = await call("propose", 1, proposed(1));
  const b = await call("propose", 2, proposed(2, a.commits[0]!));
  await assert.rejects(call("propose", 3, proposed(3, b.commits[0]!)), /full/);
  await call("accept", await proof(b));
  await assert.rejects(call("prepare", b.attempt), /head not ready/);
  await call("accept", await proof(a));
  const intent = await call("prepare", a.attempt);
  for (const name of ["PRIMARY", "MIRROR"]) {
    const stored = await (
      await mf.getR2Bucket(name)
    ).get("landings/" + scope + "/" + intent.tip);
    assert.ok(stored);
  }
  await assert.rejects(call("invalidate", a.attempt), /resolve push/);
  await assert.rejects(call("confirm", a.attempt, base), /unconfirmed/);
  await assert.rejects(call("prepare", a.attempt), /pending/);
  await call("confirm", a.attempt, intent.tip);
  assert.equal((await call("prepare", b.attempt)).parent, intent.tip);
  await call("confirm", b.attempt, b.commits[0]!);
  assert.deepEqual((await call("status")).slots, []);
});
test("a failed predecessor invalidates its successors and old evidence", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize", base);
  const a = await call("propose", 1, proposed(1));
  await assert.rejects(call("propose", 1, proposed(2)), /queue changed/);
  await assert.rejects(call("propose", 2, proposed(2)), /wrong base/);
  const b = await call("propose", 2, proposed(2, a.commits[0]!));
  const old = await proof(b);
  await call("accept", old);
  assert.deepEqual(await call("invalidate", a.attempt), [1, 2]);
  const next = await call("propose", 5, proposed(2));
  assert.equal(next.attempt, 3);
  await assert.rejects(call("accept", old), /superseded/);
  await assert.rejects(
    call("accept", await proof({ ...next, parent: a.commits[0]! })),
    /wrong proposal/,
  );
});
test("reject forged, expired and mismatched signatures and conflicting replicas", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize", base);
  const a = await call("propose", 1, proposed(1));
  const tokens = await proof(a);
  const data = { ...a, snapshot: "b".repeat(64), root: "c".repeat(64) };
  await assert.rejects(
    call("accept", {
      ...tokens,
      verification: await sign(data, "verifier", review.privateKey),
    }),
  );
  await assert.rejects(
    call("accept", {
      ...tokens,
      review: await sign(data, "review", review.privateKey, "-1m"),
    }),
  );
  await assert.rejects(
    call("accept", {
      ...tokens,
      review: await sign({ ...data, attempt: 2 }, "review", review.privateKey),
    }),
    /mismatch/,
  );
  await call("accept", tokens);
  await (
    await mf.getR2Bucket("MIRROR")
  ).put("landings/" + scope + "/" + a.commits[0]!, "wrong");
  await assert.rejects(call("prepare", 1), /conflicting/);
  assert.equal((await call("status")).intent, undefined);
});

test("a restart preserves the pending push until Git confirms the exact tip", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "pipeline-"));
  let worker = await runtime(dir);
  t.after(async () => {
    await worker.mf.dispose();
    await rm(dir, { recursive: true, force: true });
  });
  await worker.call("initialize", base);
  const a = await worker.call("propose", 1, proposed(1));
  const tokens = await proof(a);
  await worker.call("accept", tokens);
  await worker.call("accept", tokens);
  const intent = await worker.call("prepare", 1);
  await worker.mf.dispose();
  worker = await runtime(dir);
  assert.equal((await worker.call("status")).intent, 1);
  await assert.rejects(worker.call("prepare", 1), /pending/);
  await worker.call("confirm", 1, intent.tip);
  assert.equal((await worker.call("status")).base, intent.tip);
});

test("concurrent prepares produce one intent", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize", base);
  const a = await call("propose", 1, proposed(1));
  await call("accept", await proof(a));
  const results = await Promise.allSettled([
    call("prepare", 1),
    call("prepare", 1),
  ]);
  assert.equal(results.filter((r) => r.status === "fulfilled").length, 1);
  assert.equal((await call("status")).intent, 1);
});

test("review and verification cannot share a key", async (t) => {
  const { call, mf } = await runtime(undefined, review.publicKey);
  t.after(() => mf.dispose());
  await call("initialize", base);
  const a = await call("propose", 1, proposed(1));
  await assert.rejects(call("accept", await proof(a)), /independent keys/);
});
