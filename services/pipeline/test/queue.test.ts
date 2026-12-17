import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import assert from "node:assert/strict";
import { build } from "esbuild";
import { convertV4MiniflareOptions, Miniflare, Log, LogLevel } from "miniflare";
import { SignJWT, generateKeyPair, exportSPKI } from "jose";
import type Validator from "../src/validator.ts";
import type Writer from "../src/writer.ts";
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
 import Writer,{MergeQueue} from './src/writer.ts'
 export {MergeQueue}
 // Only the test bundle exposes private object methods over HTTP.
 export default {async fetch(req,env,ctx){
 const [method,...args]=await req.json()
 try {
 const target=method==="admit"?new Writer(ctx,env):method==="stage"?env.VALIDATOR:env.QUEUE.getByName(env.SCOPE)
 const result=await target[method](...args)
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
const validator = await build({
  entryPoints: ["src/validator.ts"],
  bundle: true,
  write: false,
  external: ["cloudflare:workers"],
  format: "esm",
  platform: "browser",
});
async function runtime(
  storage?: string,
  verifierKey = verifier.publicKey,
  delay = false,
) {
  const bindings = {
    SCOPE: scope,
    POLICY: policy,
    REVIEW_KEY: await exportSPKI(review.publicKey),
    VERIFIER_KEY: await exportSPKI(verifierKey),
  };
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
          bindings,
          serviceBindings: { VALIDATOR: "validator" },
        },
        {
          name: "validator",
          modules: true,
          script: delay
            ? `import {WorkerEntrypoint, DurableObject} from "cloudflare:workers"; export class Validation extends DurableObject {} export default class Slow extends WorkerEntrypoint {async ready(){await new Promise(r=>setTimeout(r,250));throw Error("slow reply")}}`
            : validator.outputFiles[0]!.text,
          compatibilityDate: "2026-06-01",
          bindings,
          durableObjects: {
            VALIDATIONS: { className: "Validation", useSQLite: true },
          },
          r2Buckets: ["PRIMARY", "MIRROR"],
        },
      ],
    }),
    ...(storage ? { resourcePersistencePath: storage } : {}),
  });
  type Methods = Pick<
    MergeQueue,
    "status" | "initialize" | "propose" | "invalidate" | "prepare" | "confirm"
  > &
    Pick<Validator, "stage"> &
    Pick<Writer, "admit">;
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
  const commit = n.toString(16).padStart(40, "0");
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
test("32 candidates validate independently and land in parent order", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize", base);
  const batches: Candidate[] = [];
  for (let n = 1; n <= 32; n++)
    batches.push(
      await call("propose", n, proposed(n, batches.at(-1)?.commits[0])),
    );
  await Promise.all(
    batches.slice(1).map(async (c) => call("stage", c.attempt, await proof(c))),
  );
  await assert.rejects(call("prepare", 2, Date.now()), /not first/);
  await call("stage", 1, await proof(batches[0]!));
  for (const c of batches) {
    const intent = await call("admit", c.attempt);
    assert.equal(intent.tip, c.commits[0]);
    await call("confirm", c.attempt, intent.tip);
  }
  assert.equal((await call("status")).head, undefined);
});
test("invalidating a parent rejects its previously prepared descendants", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize", base);
  const a = await call("propose", 1, proposed(1));
  await assert.rejects(call("propose", 1, proposed(2)), /queue changed/);
  await assert.rejects(call("propose", 2, proposed(2)), /wrong base/);
  const b = await call("propose", 2, proposed(2, a.commits[0]));
  await call("stage", 2, await proof(b));
  assert.equal(await call("invalidate", 1), 2);
  const next = await call("propose", 4, proposed(3));
  assert.equal(next.attempt, 3);
  await assert.rejects(call("prepare", 2, Date.now()), /not first/);
  await call("stage", 3, await proof({ ...next, parent: a.commits[0]! }));
  await assert.rejects(call("prepare", 3, Date.now()), /wrong proposal/);
});
test("admission expires without a push, and a fresh check can succeed", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize", base);
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  for (const name of ["PRIMARY", "MIRROR"]) {
    const stored = await (
      await mf.getR2Bucket(name, "validator")
    ).get("landings/" + scope + "/" + a.commits[0]);
    assert.ok(stored);
  }
  await assert.rejects(call("prepare", 1, Date.now() - 2001), /deadline/);
  assert.equal((await call("status")).intent, undefined);
  const status = await call("status");
  assert.equal(status.head, undefined);
  const retry = await call("propose", status.version, proposed(2));
  await call("stage", retry.attempt, await proof(retry));
  const start = Date.now();
  const intent = await call("prepare", retry.attempt, start);
  assert.equal(intent.sendBefore, start + 2000);
  await assert.rejects(call("invalidate", retry.attempt), /resolve push/);
  await assert.rejects(call("confirm", retry.attempt, base), /unconfirmed/);
});
test("reject forged, expired and mismatched signatures and conflicting replicas", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize", base);
  const a = await call("propose", 1, proposed(1));
  const tokens = await proof(a);
  const data = { ...a, snapshot: "b".repeat(64), root: "c".repeat(64) };
  await assert.rejects(
    call("stage", 1, {
      ...tokens,
      verification: await sign(data, "verifier", review.privateKey),
    }),
  );
  await assert.rejects(
    call("stage", 1, {
      ...tokens,
      review: await sign(data, "review", review.privateKey, "-1m"),
    }),
  );
  await assert.rejects(
    call("stage", 1, {
      ...tokens,
      review: await sign({ ...data, attempt: 2 }, "review", review.privateKey),
    }),
    /mismatch/,
  );
  await (
    await mf.getR2Bucket("MIRROR", "validator")
  ).put("landings/" + scope + "/" + a.commits[0]!, "wrong");
  await assert.rejects(call("stage", 1, tokens), /conflicting/);
  await assert.rejects(call("prepare", 1, Date.now()), /not ready/);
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
  await worker.call("stage", 1, tokens);
  await worker.call("stage", 1, tokens);
  const intent = await worker.call("prepare", 1, Date.now());
  await worker.mf.dispose();
  worker = await runtime(dir);
  assert.equal((await worker.call("status")).intent, 1);
  await assert.rejects(worker.call("prepare", 1, Date.now()), /pending/);
  await worker.call("confirm", 1, intent.tip);
  assert.equal((await worker.call("status")).base, intent.tip);
});

test("concurrent prepares produce one intent", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize", base);
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  const results = await Promise.allSettled([
    call("prepare", 1, Date.now()),
    call("prepare", 1, Date.now()),
  ]);
  assert.equal(results.filter((r) => r.status === "fulfilled").length, 1);
  assert.equal((await call("status")).intent, 1);
});

test("review and verification cannot share a key", async (t) => {
  const { call, mf } = await runtime(undefined, review.publicKey);
  t.after(() => mf.dispose());
  await call("initialize", base);
  const a = await call("propose", 1, proposed(1));
  await assert.rejects(call("stage", 1, await proof(a)), /independent keys/);
});

test("a slow read cannot leave a late intent", async (t) => {
  const { call, mf } = await runtime(undefined, verifier.publicKey, true);
  t.after(() => mf.dispose());
  await call("initialize", base);
  await call("propose", 1, proposed(1));
  await assert.rejects(call("prepare", 1, Date.now() - 1900), /deadline/);
  assert.equal((await call("status")).head, undefined);
  await new Promise((r) => setTimeout(r, 300));
  assert.equal((await call("status")).intent, undefined);
});
test("a duplicate PR rolls back the reservation and cancellation frees its members", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize", base);
  const a = await call("propose", 1, proposed(1));
  const b = proposed(2, a.commits[0]);
  await assert.rejects(
    call("propose", 2, { ...b, heads: [...b.heads, ...a.heads] }),
    /duplicate/,
  );
  assert.equal((await call("propose", 2, b)).attempt, 2);
  assert.equal(await call("invalidate", 2), 1);
  assert.equal((await call("propose", 4, b)).attempt, 3);
});
