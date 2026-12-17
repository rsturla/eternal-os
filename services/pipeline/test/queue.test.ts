import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import assert from "node:assert/strict";
import { build } from "esbuild";
import { convertV4MiniflareOptions, Miniflare, Log, LogLevel } from "miniflare";
import { SignJWT, generateKeyPair, exportSPKI } from "jose";
import { gitService } from "../src/git-service.ts";
import type { Git } from "../src/git.ts";
import type Validator from "../src/validator.ts";
import type Writer from "../src/writer.ts";
import type { MergeQueue } from "../src/writer.ts";
import type { Admission, Candidate } from "../src/evidence.ts";

const scope = "test/eternal/main",
  policy = "a".repeat(64);
const base = "0".repeat(40);
const review = await generateKeyPair("ES256"),
  verifier = await generateKeyPair("ES256");
const gitDouble = `
let mode = "accepted";
let verifyMode = "approved";
let pushes = 0;
let verifies = 0;
let remote = ${JSON.stringify(base)};
const arg = async (request) => (await request.json())[0];
export default {
  async fetch(request) {
    const path = new URL(request.url).pathname;
    if (request.method !== "POST") return new Response(null, { status: 405 });
    if (path === "/read") {
      if (mode === "read-throw") return new Response(null, { status: 500 });
      return Response.json(remote);
    }
    if (path === "/push") {
      pushes++;
      const intent = await request.json();
      if (mode === "throw") return new Response(null, { status: 500 });
      if (mode === "rejected" || mode === "expired" || mode === "unknown" || mode === "unavailable")
        return Response.json(mode);
      remote = intent.tip;
      return Response.json("accepted");
    }
    if (path === "/verify") {
      verifies++;
      await request.json();
      if (verifyMode === "throw") return new Response(null, { status: 500 });
      if (verifyMode === "malformed") return Response.json({ nope: true });
      return Response.json(verifyMode);
    }
    if (path === "/setMode") { mode = await arg(request); return Response.json(null); }
    if (path === "/setVerify") { verifyMode = await arg(request); return Response.json(null); }
    if (path === "/setRemote") { remote = await arg(request); return Response.json(null); }
    if (path === "/pushCount") return Response.json(pushes);
    if (path === "/verifyCount") return Response.json(verifies);
    return new Response(null, { status: 404 });
  },
};`;
const bundle = await build({
  stdin: {
    contents: `
 import Writer,{MergeQueue} from './src/writer.ts'
 export {MergeQueue}
 // Only the test bundle exposes private object methods over HTTP.
 export default {async fetch(req,env,ctx){
 const [method,...args]=await req.json()
 try {
 let target = env.QUEUE.getByName(env.SCOPE)
 if (method === "stage") target = env.VALIDATOR
 if (["initialize", "admit", "reconcile"].includes(method)) target = new Writer(ctx, env)
 if (method === "git") {
   const name = args.shift()
   const reply = await env.GIT.fetch("https://git.internal/" + name, { method: "POST", body: JSON.stringify(args) })
   if (!reply.ok) throw new Error("git double failed")
   return Response.json((await reply.json()) ?? null)
 }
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
  git: string | ((request: Request) => Promise<Response>) = "git",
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
          serviceBindings: { VALIDATOR: "validator", GIT: git },
        },
        ...(git === "git"
          ? [
              {
                name: "git",
                modules: true,
                script: gitDouble,
                compatibilityDate: "2026-06-01",
              },
            ]
          : []),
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
    "status" | "propose" | "invalidate" | "prepare" | "confirm"
  > &
    Pick<Validator, "stage"> &
    Pick<Writer, "initialize" | "admit" | "reconcile"> & {
      git: (
        ...args:
          | ["setMode" | "setRemote" | "setVerify", string]
          | ["pushCount"]
          | ["verifyCount"]
      ) => Promise<number | void>;
    };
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
  await call("initialize");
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
    assert.equal(await call("admit", c.attempt), "landed");
  }
  const landed = await call("status");
  assert.equal(landed.head, undefined);
  assert.equal(landed.base, batches.at(-1)!.commits[0]);
});
test("invalidating a parent rejects its previously prepared descendants", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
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
  await call("initialize");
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
  await call("initialize");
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

test("an uncertain push stays locked across a restart until the trusted read shows the tip", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "pipeline-"));
  let worker = await runtime(dir);
  t.after(async () => {
    await worker.mf.dispose();
    await rm(dir, { recursive: true, force: true });
  });
  await worker.call("initialize");
  const a = await worker.call("propose", 1, proposed(1));
  await worker.call("stage", 1, await proof(a));
  await worker.call("git", "setMode", "unknown");
  assert.equal(await worker.call("admit", 1), "locked");
  await worker.mf.dispose();
  worker = await runtime(dir);
  assert.equal((await worker.call("status")).intent, 1);
  await assert.rejects(worker.call("admit", 1), /push pending/);
  assert.equal(await worker.call("reconcile"), "locked");
  await worker.call("git", "setRemote", "5".repeat(40));
  assert.equal(await worker.call("reconcile"), "locked");
  await worker.call("git", "setRemote", a.commits[0]!);
  assert.equal(await worker.call("reconcile"), "landed");
  assert.equal(await worker.call("git", "pushCount"), 0);
  assert.equal((await worker.call("status")).base, a.commits[0]);
});

test("a rejected or expired push releases the suffix", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  await call("propose", 2, proposed(3, a.commits[0]));
  await call("git", "setMode", "rejected");
  assert.equal(await call("admit", 1), "rejected");
  let status = await call("status");
  assert.equal(status.intent, undefined);
  assert.equal(status.head, undefined);
  assert.equal(status.base, base);
  const b = await call("propose", status.version, proposed(2));
  await call("stage", b.attempt, await proof(b));
  await call("git", "setMode", "expired");
  assert.equal(await call("admit", b.attempt), "expired");
  status = await call("status");
  assert.equal(status.intent, undefined);
  assert.equal(status.head, undefined);
  assert.equal(status.base, base);
});

test("a failed send stays locked and never resends", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  await call("git", "setMode", "throw");
  await assert.rejects(call("admit", 1), /git unavailable/);
  assert.equal((await call("status")).intent, 1);
  await assert.rejects(call("admit", 1), /push pending/);
  await call("git", "setMode", "read-throw");
  await assert.rejects(call("reconcile"), /read failed/);
  assert.equal((await call("status")).intent, 1);
  await call("git", "setMode", "accepted");
  assert.equal(await call("reconcile"), "locked");
  await call("git", "setRemote", a.commits[0]!);
  assert.equal(await call("reconcile"), "landed");
  assert.equal((await call("status")).base, a.commits[0]);
});

test("initialization takes the base from the trusted read only", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  const start = "d".repeat(40);
  await call("git", "setRemote", start);
  await call("initialize");
  await assert.rejects(call("initialize"), /already initialized/);
  assert.equal(await call("reconcile"), "idle");
  const status = await call("status");
  assert.equal(status.base, start);
  assert.equal(status.parent, start);
  const a = await call("propose", status.version, proposed(1, start));
  await call("stage", a.attempt, await proof(a));
  assert.equal(await call("admit", a.attempt), "landed");
  assert.equal((await call("status")).base, a.commits[0]);
});

test("concurrent admits produce one landed push", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  const results = await Promise.allSettled([
    call("admit", 1),
    call("admit", 1),
  ]);
  const ok = results.filter((r) => r.status === "fulfilled");
  assert.equal(await call("git", "pushCount"), 1);
  assert.equal(ok.length, 1);
  assert.equal(ok[0]!.value, "landed");
  const status = await call("status");
  assert.equal(status.intent, undefined);
  assert.equal(status.base, a.commits[0]);
});

test("review and verification cannot share a key", async (t) => {
  const { call, mf } = await runtime(undefined, review.publicKey);
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await assert.rejects(call("stage", 1, await proof(a)), /independent keys/);
});

test("a slow read cannot leave a late intent", async (t) => {
  const { call, mf } = await runtime(undefined, verifier.publicKey, true);
  t.after(() => mf.dispose());
  await call("initialize");
  await call("propose", 1, proposed(1));
  await assert.rejects(call("prepare", 1, Date.now() - 1900), /deadline/);
  assert.equal((await call("status")).head, undefined);
  await new Promise((r) => setTimeout(r, 300));
  assert.equal((await call("status")).intent, undefined);
});
test("a duplicate PR rolls back the reservation and cancellation frees its members", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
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

test("an unavailable ancestry check preserves both staged attempts", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  const b = await call("propose", 2, proposed(2, a.commits[0]));
  await call("stage", 1, await proof(a));
  await call("stage", 2, await proof(b));
  await call("git", "setMode", "unavailable");
  assert.equal(await call("admit", 1), "unavailable");
  assert.equal(await call("reconcile"), "idle");
  await call("git", "setMode", "accepted");
  assert.equal(await call("admit", 1), "landed");
  assert.equal(await call("admit", 2), "landed");
});

test("the private Git service rechecks the signed heads before it sends", async (t) => {
  let remote = base;
  let decision: "approved" | "rejected" | "expired" | "unavailable" =
    "approved";
  const sent: Parameters<Git["push"]>[0][] = [];
  const seen: { heads: Candidate["heads"]; sendBefore: number }[] = [];
  // A Node test double. No live Git command and no external credential.
  const git: Git = {
    async read() {
      return remote;
    },
    async push(intent) {
      sent.push(intent);
      remote = intent.tip;
      return "accepted";
    },
  };
  const service = gitService(git, async (heads, sendBefore) => {
    seen.push({ heads, sendBefore });
    return decision;
  });
  const { call, mf } = await runtime(
    undefined,
    verifier.publicKey,
    false,
    service,
  );
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  // A newly withdrawn approval blocks the send after the queue staged the
  // attempt. Nothing reaches Git and the attempt is removed.
  decision = "rejected";
  assert.equal(await call("admit", 1), "rejected");
  assert.equal(sent.length, 0);
  let status = await call("status");
  assert.equal(status.intent, undefined);
  assert.equal(status.head, undefined);
  // An unavailable check clears only the intent. The attempt stays staged.
  const b = await call("propose", status.version, proposed(2));
  await call("stage", b.attempt, await proof(b));
  decision = "unavailable";
  assert.equal(await call("admit", b.attempt), "unavailable");
  status = await call("status");
  assert.equal(status.intent, undefined);
  assert.ok(status.head);
  assert.equal(sent.length, 0);
  // An approved batch sends once, with the exact signed heads.
  decision = "approved";
  assert.equal(await call("admit", b.attempt), "landed");
  assert.equal(sent.length, 1);
  assert.deepEqual(
    seen.map((entry) => entry.heads),
    [a.heads, b.heads, b.heads, b.heads],
  );
  assert.deepEqual(sent[0], {
    attempt: b.attempt,
    parent: base,
    tip: b.commits[0],
    sendBefore: seen.at(-2)!.sendBefore,
  });
  assert.equal((await call("status")).base, b.commits[0]);
});

test("a lost private service reply keeps the intent until reconciliation", async (t) => {
  let remote = base;
  let sends = 0;
  const service = gitService(
    {
      async read() {
        return remote;
      },
      async push(intent) {
        sends++;
        remote = intent.tip;
        throw new Error("reply lost");
      },
    },
    async () => "approved",
  );
  const { call, mf } = await runtime(
    undefined,
    verifier.publicKey,
    false,
    service,
  );
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  await assert.rejects(call("admit", 1));
  assert.equal((await call("status")).intent, 1);
  assert.equal(await call("reconcile"), "landed");
  assert.equal(sends, 1);
});

test("a late withdrawal freezes the branch and restored approval cannot unfreeze it", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  await call("git", "setVerify", "rejected");
  assert.equal(await call("admit", 1), "frozen");
  assert.equal(await call("git", "pushCount"), 1);
  let status = await call("status");
  assert.equal(status.intent, 1);
  assert.deepEqual(status.frozen, { id: 1, tip: a.commits[0] });
  assert.equal(status.base, base);
  await assert.rejects(
    call("propose", status.version, proposed(2, status.parent)),
    /branch frozen/,
  );
  await assert.rejects(call("invalidate", 1), /branch frozen/);
  assert.deepEqual(await call("status"), status);
  // Approval restored. No reconciliation, admission, or confirm unfreezes.
  await call("git", "setVerify", "approved");
  assert.equal(await call("reconcile"), "frozen");
  await assert.rejects(call("admit", 1), /push pending/);
  assert.equal(await call("confirm", 1, a.commits[0]!), "frozen");
  status = await call("status");
  assert.equal(status.intent, 1);
  assert.deepEqual(status.frozen, { id: 1, tip: a.commits[0] });
  assert.equal(status.base, base);
  assert.equal(await call("git", "pushCount"), 1);
  assert.equal(await call("git", "verifyCount"), 1);
});

test("recovery detects a withdrawal and the freeze survives another restart", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "pipeline-"));
  let worker = await runtime(dir);
  t.after(async () => {
    await worker.mf.dispose();
    await rm(dir, { recursive: true, force: true });
  });
  await worker.call("initialize");
  const a = await worker.call("propose", 1, proposed(1));
  await worker.call("stage", 1, await proof(a));
  await worker.call("git", "setVerify", "unavailable");
  assert.equal(await worker.call("admit", 1), "locked");
  await worker.mf.dispose();
  worker = await runtime(dir);
  await worker.call("git", "setRemote", a.commits[0]!);
  await worker.call("git", "setVerify", "rejected");
  assert.equal(await worker.call("reconcile"), "frozen");
  assert.equal(await worker.call("git", "pushCount"), 0);
  await worker.mf.dispose();
  worker = await runtime(dir);
  let status = await worker.call("status");
  assert.equal(status.intent, 1);
  assert.deepEqual(status.frozen, { id: 1, tip: a.commits[0] });
  assert.equal(status.base, base);
  await worker.call("git", "setVerify", "approved");
  assert.equal(await worker.call("reconcile"), "frozen");
  status = await worker.call("status");
  assert.equal(status.intent, 1);
  assert.deepEqual(status.frozen, { id: 1, tip: a.commits[0] });
  assert.equal(status.base, base);
  await assert.rejects(worker.call("admit", 1), /push pending/);
  assert.equal(await worker.call("git", "pushCount"), 0);
});

test("a transient verify failure keeps the intent until reconciliation lands", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  await call("git", "setVerify", "unavailable");
  assert.equal(await call("admit", 1), "locked");
  assert.equal((await call("status")).intent, 1);
  assert.equal((await call("status")).frozen, undefined);
  await call("git", "setVerify", "expired");
  assert.equal(await call("reconcile"), "locked");
  await call("git", "setVerify", "malformed");
  assert.equal(await call("reconcile"), "locked");
  await call("git", "setVerify", "throw");
  assert.equal(await call("reconcile"), "locked");
  assert.equal((await call("status")).intent, 1);
  await call("git", "setVerify", "approved");
  assert.equal(await call("reconcile"), "landed");
  const status = await call("status");
  assert.equal(status.intent, undefined);
  assert.equal(status.frozen, undefined);
  assert.equal(status.base, a.commits[0]);
  // One push for the whole sequence. Verification never resends.
  assert.equal(await call("git", "pushCount"), 1);
});

test("admission and reconciliation share a single post-push decision", async (t) => {
  let start!: () => void;
  let release!: () => void;
  const started = new Promise<void>((resolve) => {
    start = resolve;
  });
  const blocked = new Promise<void>((resolve) => {
    release = resolve;
  });
  let remote = base;
  let checks = 0;
  const handler = gitService(
    {
      async read() {
        return remote;
      },
      async push(intent) {
        remote = intent.tip;
        return "accepted";
      },
    },
    async () => {
      checks++;
      if (checks !== 2) return "approved";
      start();
      await blocked;
      return "rejected";
    },
  );
  const { call, mf } = await runtime(
    undefined,
    verifier.publicKey,
    false,
    handler,
  );
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  const admission = call("admit", 1);
  await started;
  const recovery = call("reconcile");
  await new Promise((resolve) => setTimeout(resolve, 50));
  release();
  assert.deepEqual(await Promise.all([admission, recovery]), [
    "frozen",
    "frozen",
  ]);
  assert.equal(checks, 2);
  assert.equal((await call("status")).base, base);
});
