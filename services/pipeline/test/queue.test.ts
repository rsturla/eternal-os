import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import assert from "node:assert/strict";
import { build } from "esbuild";
import { convertV4MiniflareOptions, Miniflare, Log, LogLevel } from "miniflare";
import { SignJWT, generateKeyPair, exportSPKI } from "jose";
import { signRecovery } from "../src/sign-recovery.ts";
import { withInstallationToken } from "../src/git-handler.ts";
import { gitService } from "../src/git-service.ts";
import { gitOrigin } from "../src/git-contract.ts";
import type { Git } from "../src/git.ts";
import type Validator from "../src/validator.ts";
import type Writer from "../src/writer.ts";
import type { MergeQueue } from "../src/writer.ts";
import { recordKey, type Admission, type Candidate } from "../src/evidence.ts";

const scope = "test/eternal/main",
  policy = "a".repeat(64);
const base = "0".repeat(40);
const review = await generateKeyPair("ES256"),
  verifier = await generateKeyPair("ES256"),
  recoveryKey = await generateKeyPair("ES256");
const testGitSecret = "f".repeat(64);
type GitHandler = (request: Request) => Promise<Response>;

function gitDouble(): GitHandler {
  let mode = "accepted";
  let verifyMode = "approved";
  let pushes = 0;
  let verifies = 0;
  let remote = base;
  const arg = async (request: Request) =>
    ((await request.json()) as unknown[])[0] as string;
  return async (request) => {
    const path = new URL(request.url).pathname;
    if (request.method !== "POST") return new Response(null, { status: 405 });
    if (path === "/read") {
      if (mode === "read-throw") return new Response(null, { status: 500 });
      return Response.json(remote);
    }
    if (path === "/push") {
      pushes++;
      const intent = (await request.json()) as { tip: string };
      if (mode === "throw") return new Response(null, { status: 500 });
      if (
        mode === "rejected" ||
        mode === "expired" ||
        mode === "unknown" ||
        mode === "unavailable"
      )
        return Response.json(mode);
      remote = intent.tip;
      if (mode === "lost-reply") return new Response(null, { status: 500 });
      return Response.json("accepted");
    }
    if (path === "/verify") {
      verifies++;
      await request.json();
      if (verifyMode === "throw") return new Response(null, { status: 500 });
      if (verifyMode === "malformed") return Response.json({ nope: true });
      return Response.json(verifyMode);
    }
    if (path === "/setMode") {
      mode = await arg(request);
      return Response.json(null);
    }
    if (path === "/setVerify") {
      verifyMode = await arg(request);
      return Response.json(null);
    }
    if (path === "/setRemote") {
      remote = await arg(request);
      return Response.json(null);
    }
    if (path === "/pushCount") return Response.json(pushes);
    if (path === "/verifyCount") return Response.json(verifies);
    return new Response(null, { status: 404 });
  };
}

function localGit(handler: GitHandler, secret = testGitSecret): GitHandler {
  return async (request) => {
    if (request.headers.get("Authorization") !== `Bearer ${secret}`)
      return new Response(null, { status: 401 });
    const url = new URL(request.url);
    if (url.origin !== "http://git.internal")
      return new Response(null, { status: 404 });
    const canonical = new Request(gitOrigin + url.pathname, {
      method: request.method,
      body: await request.text(),
    });
    return handler(canonical);
  };
}
const bundle = await build({
  stdin: {
    contents: `
 import Writer,{MergeQueue} from './src/writer.ts'
 class TestMergeQueue extends MergeQueue {
   constructor(ctx, env) {
     super(ctx, env)
     this.testContext = ctx
   }
   async alarm() {
     await super.alarm()
     this.runs = (this.runs ?? 0) + 1
   }
   failAlarm() {
     this.testContext.storage.setAlarm = async () => { throw new Error("alarm unavailable") }
   }
   alarmCount() { return this.runs ?? 0 }
   getAlarm() { return this.testContext.storage.getAlarm() }
   setAlarm(time) { return this.testContext.storage.setAlarm(time) }
 }
 export {TestMergeQueue as MergeQueue}
 // Only the test bundle exposes private object methods over HTTP.
 export default {async fetch(req,env,ctx){
 const [method,...args]=await req.json()
 try {
 let target = env.QUEUE.getByName(env.SCOPE)
 if (method === "stage") target = env.VALIDATOR
 if (["landPrepared", "branchTip", "initialize", "invalidate", "admit", "reconcile", "recover", "recoveryRecord"].includes(method)) target = new Writer(ctx, env)
 if (method === "git") {
   const name = args.shift()
   const reply = await env.GIT.fetch("http://git.internal/" + name, {
     method: "POST",
     headers: { Authorization: "Bearer " + env.GIT_SECRET },
     body: JSON.stringify(args),
   })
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
  git: GitHandler | null = gitDouble(),
  gitSecret: string | null = testGitSecret,
  mode: string | null = "active",
) {
  const bindings = {
    ...(mode === null ? {} : { WRITER_MODE: mode }),
    SCOPE: scope,
    POLICY: policy,
    REVIEW_KEY: await exportSPKI(review.publicKey),
    VERIFIER_KEY: await exportSPKI(verifierKey),
    RECOVERY_KEY: await exportSPKI(recoveryKey.publicKey),
    ...(gitSecret === null ? {} : { GIT_SECRET: gitSecret }),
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
          serviceBindings: {
            VALIDATOR: "validator",
            ...(git ? { GIT: localGit(git) } : {}),
          },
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
    | "status"
    | "propose"
    | "followPublished"
    | "invalidate"
    | "prepare"
    | "confirm"
    | "eligible"
  > &
    Pick<Validator, "stage"> &
    Pick<
      Writer,
      | "landPrepared"
      | "branchTip"
      | "initialize"
      | "admit"
      | "reconcile"
      | "recover"
      | "recoveryRecord"
    > & {
      git: (
        ...args:
          | ["setMode" | "setRemote" | "setVerify", string]
          | ["pushCount"]
          | ["verifyCount"]
      ) => Promise<number | void>;
    } & {
      failAlarm: () => Promise<void>;
      alarmCount: () => Promise<number>;
      getAlarm: () => Promise<number | null>;
      setAlarm: (time: number) => Promise<void>;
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
type Runtime = Awaited<ReturnType<typeof runtime>>;
async function prepared(worker: Runtime) {
  await worker.call("initialize");
  const candidate = await worker.call("propose", 1, proposed(1));
  await worker.call("stage", 1, await proof(candidate));
  await worker.call("prepare", 1, Date.now());
  return candidate;
}
async function runAutomaticAlarm(worker: Runtime) {
  const before = await worker.call("alarmCount");
  await worker.call("setAlarm", Date.now());
  const deadline = Date.now() + 3000;
  while (Date.now() < deadline) {
    const completed = await worker.call("alarmCount");
    if (completed > before) return completed;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.fail("alarm did not complete");
}
// Sign an operator recovery request. Options replace the defaults.
function recoverySign(
  claims: {
    attempt: number;
    tip: string;
    version: number;
    policy: string;
    reason: string;
  },
  options: {
    key?: CryptoKey;
    issuer?: string;
    audience?: string;
    subject?: string;
    expiry?: string;
  } = {},
) {
  return new SignJWT({ ...claims })
    .setProtectedHeader({ alg: "ES256" })
    .setIssuer(options.issuer ?? "recovery")
    .setAudience(options.audience ?? scope)
    .setSubject(options.subject ?? "on-call")
    .setIssuedAt()
    .setExpirationTime(options.expiry ?? "3m")
    .sign(options.key ?? recoveryKey.privateKey);
}
// Land one attempt, then freeze the branch on a late rejection.
async function frozenBranch(worker: Runtime) {
  await worker.call("initialize");
  const a = await worker.call("propose", 1, proposed(1));
  await worker.call("stage", 1, await proof(a));
  await worker.call("git", "setVerify", "rejected");
  assert.equal(await worker.call("admit", 1), "frozen");
  return a;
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
    ).get(recordKey({ SCOPE: scope }, a.commits[0]!, a.attempt));
    assert.ok(stored);
  }
  await assert.rejects(call("prepare", 1, Date.now() - 2001), /deadline/);
  assert.equal((await call("status")).intent, undefined);
  const status = await call("status");
  assert.equal(status.head, undefined);
  const retry = await call("propose", status.version, proposed(1));
  const fresh = await proof(retry);
  await call("stage", retry.attempt, fresh);
  for (const name of ["PRIMARY", "MIRROR"]) {
    const bucket = await mf.getR2Bucket(name, "validator");
    const key = (id: number) => recordKey({ SCOPE: scope }, a.commits[0]!, id);
    assert.ok(await bucket.get(key(a.attempt)));
    assert.deepEqual(
      await (await bucket.get(key(retry.attempt)))?.json(),
      fresh,
    );
  }
  const start = Date.now();
  const intent = await call("prepare", retry.attempt, start);
  assert.equal(intent.sendBefore, start + 2000);
  await assert.rejects(call("invalidate", retry.attempt), /resolve push/);
  await assert.rejects(call("confirm", retry.attempt, base), /unconfirmed/);
});
async function invalidGitConfigCase(
  secret: string | null,
  missingBinding = false,
) {
  const dir = await mkdtemp(join(tmpdir(), "pipeline-"));
  const double = gitDouble();
  let calls = 0;
  const git: GitHandler = async (request) => {
    calls++;
    return double(request);
  };
  let mf: Miniflare | undefined;
  try {
    let worker = await runtime(dir, verifier.publicKey, false, git);
    mf = worker.mf;
    await worker.call("initialize");
    const candidate = await worker.call("propose", 1, proposed(1));
    await worker.call("stage", 1, await proof(candidate));
    await mf.dispose();
    calls = 0;
    worker = await runtime(
      dir,
      verifier.publicKey,
      false,
      missingBinding ? null : git,
      secret,
    );
    mf = worker.mf;
    await assert.rejects(
      worker.call("prepare", 1, Date.now()),
      missingBinding ? /missing Git binding/ : /invalid GIT_SECRET/,
    );
    const status = await worker.call("status");
    assert.equal(status.intent, undefined);
    assert.equal(calls, 0);
  } finally {
    await mf?.dispose();
    await rm(dir, { recursive: true, force: true });
  }
}
test("a missing Git binding fails closed before intent", async () => {
  await invalidGitConfigCase(testGitSecret, true);
});
test("a missing Git secret fails closed before intent", async () => {
  await invalidGitConfigCase(null);
});
test("an invalid Git secret fails closed before intent", async () => {
  await invalidGitConfigCase("F".repeat(64));
});
test("a redirected push stays locked and never forwards credentials", async (t) => {
  const paths: string[] = [];
  const git: GitHandler = async (request) => {
    const path = new URL(request.url).pathname;
    paths.push(path);
    if (path === "/read") return Response.json(base);
    return Response.redirect("http://git.internal/read", 307);
  };
  const { call, mf } = await runtime(undefined, verifier.publicKey, false, git);
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  await assert.rejects(call("admit", 1), /git unavailable/);
  assert.equal((await call("status")).intent, 1);
  assert.deepEqual(paths, ["/read", "/push"]);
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
  ).put(recordKey({ SCOPE: scope }, a.commits[0]!, a.attempt), "wrong");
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

test("alarm scheduling failure leaves no intent and never sends", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  await call("failAlarm");
  await assert.rejects(call("admit", 1), /alarm unavailable/);
  assert.equal((await call("status")).intent, undefined);
  assert.equal(await call("git", "pushCount"), 0);
});

test("an alarm confirms a pending push after token issuance recovers", async (t) => {
  let remote = base;
  let pushes = 0;
  const git: Git = {
    read: async () => remote,
    async push(intent) {
      pushes++;
      remote = intent.tip;
      return "accepted";
    },
  };
  let afterPush = 0;
  const adapter = withInstallationToken(
    async () => {
      // Let the trusted read succeed, then fail token issuance for /verify.
      if (pushes && ++afterPush === 2) throw new Error("token unavailable");
      return { token: "test", expiresAt: Date.now() + 60_000 };
    },
    () => gitService(git, async () => "approved"),
  );
  const worker = await runtime(undefined, verifier.publicKey, false, adapter);
  t.after(() => worker.mf.dispose());
  const { call } = worker;
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  assert.equal(await call("admit", 1), "locked");
  await runAutomaticAlarm(worker);
  assert.equal((await call("status")).base, a.commits[0]);
  assert.equal(pushes, 1);
});

test("a successor with a lost reply settles on its own alarm without resending", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  const b = await call("propose", 2, proposed(2, a.commits[0]));
  await call("stage", 2, await proof(b));
  assert.equal(await call("admit", 1), "landed");
  await call("git", "setMode", "lost-reply");
  await assert.rejects(call("admit", 2), /git unavailable/);
  const deadline = Date.now() + 5000;
  while (Date.now() < deadline && (await call("status")).intent) {
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  assert.equal((await call("status")).base, b.commits[0]);
  assert.equal(await call("git", "pushCount"), 2);
  assert.equal((await call("status")).pending, undefined);
});

test("a persisted alarm survives restart and confirms the exact tip automatically", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "pipeline-"));
  let worker = await runtime(dir);
  t.after(async () => {
    await worker.mf.dispose();
    await rm(dir, { recursive: true, force: true });
  });
  const a = await prepared(worker);
  const scheduled = await worker.call("getAlarm");
  assert.ok(scheduled !== null);
  await worker.mf.dispose();
  worker = await runtime(dir);
  assert.equal(await worker.call("getAlarm"), scheduled);
  await worker.call("git", "setRemote", a.commits[0]!);
  await worker.call("git", "setVerify", "approved");
  assert.equal(await runAutomaticAlarm(worker), 1);
  const status = await worker.call("status");
  assert.equal(status.intent, undefined);
  assert.equal(status.frozen, undefined);
  assert.equal(status.base, a.commits[0]);
  assert.equal(status.pending, undefined);
  // A duplicate delivery after confirmation must leave the branch alone.
  assert.equal(await runAutomaticAlarm(worker), 2);
  assert.deepEqual(await worker.call("status"), status);
  assert.equal(await worker.call("getAlarm"), null);
  assert.equal(await worker.call("git", "pushCount"), 0);
  assert.equal(await worker.call("git", "verifyCount"), 1);
});

test("a transient alarm reconciliation retries and never resends", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  const a = await prepared({ call, mf });
  const version = (await call("status")).version;
  await call("git", "setMode", "read-throw");
  assert.equal(await runAutomaticAlarm({ call, mf }), 1);
  let status = await call("status");
  assert.equal(status.intent, 1);
  assert.equal(status.frozen, undefined);
  assert.equal(status.base, base);
  assert.equal(status.pending?.retries, 1);
  await call("git", "setMode", "accepted");
  assert.equal(status.pending?.nextRetryAt, await call("getAlarm"));
  assert.equal(await call("git", "verifyCount"), 0);
  await call("git", "setRemote", a.commits[0]!);
  await call("git", "setVerify", "unavailable");
  assert.equal(await runAutomaticAlarm({ call, mf }), 2);
  status = await call("status");
  assert.equal(status.intent, 1);
  assert.equal(status.frozen, undefined);
  assert.equal(status.base, base);
  assert.equal(status.version, version);
  assert.equal(status.pending?.retries, 2);
  assert.equal(status.pending?.nextRetryAt, await call("getAlarm"));
  await call("git", "setVerify", "approved");
  assert.equal(await runAutomaticAlarm({ call, mf }), 3);
  status = await call("status");
  assert.equal(status.intent, undefined);
  assert.equal(status.frozen, undefined);
  assert.equal(status.base, a.commits[0]);
  assert.equal((await call("status")).pending, undefined);
  assert.equal(await call("git", "pushCount"), 0);
  assert.equal(await call("git", "verifyCount"), 2);
});

test("a rejected alarm reconciliation freezes the branch and cancels retries", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  const a = await prepared({ call, mf });
  await call("git", "setRemote", a.commits[0]!);
  await call("git", "setVerify", "rejected");
  assert.equal(await runAutomaticAlarm({ call, mf }), 1);
  const status = await call("status");
  assert.equal(status.intent, 1);
  assert.deepEqual(status.frozen, { id: 1, tip: a.commits[0] });
  assert.equal(await runAutomaticAlarm({ call, mf }), 2);
  assert.deepEqual(await call("status"), status);
  assert.equal(status.base, base);
  assert.equal((await call("status")).pending, undefined);
  assert.equal(await call("git", "pushCount"), 0);
  assert.equal(await call("git", "verifyCount"), 1);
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
  assert.equal((await call("status")).pending, undefined);
  let status = await call("status");
  assert.equal(status.intent, undefined);
  assert.equal(status.head, undefined);
  assert.equal(status.base, base);
  const b = await call("propose", status.version, proposed(2));
  await call("stage", b.attempt, await proof(b));
  await call("git", "setMode", "expired");
  assert.equal(await call("admit", b.attempt), "expired");
  assert.equal((await call("status")).pending, undefined);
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
  const second = proposed(2);
  const b = await call("propose", status.version, {
    ...second,
    heads: [{ ...second.heads[0], rpmRun: 777 }],
  });
  assert.equal(b.heads[0]?.rpmRun, 777);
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

test("a signed recovery lands once and its audit survives restarts", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "pipeline-"));
  let worker = await runtime(dir);
  t.after(async () => {
    await worker.mf.dispose();
    await rm(dir, { recursive: true, force: true });
  });
  const a = await frozenBranch(worker);
  // The freeze survives a restart and keeps its exact state.
  await worker.mf.dispose();
  worker = await runtime(dir, review.publicKey);
  const frozen = await worker.call("status");
  assert.deepEqual(frozen.frozen, { id: 1, tip: a.commits[0] });
  const token = await signRecovery(
    recoveryKey.privateKey,
    scope,
    policy,
    frozen,
    "on-call",
    "incident 42 resolved",
  );
  // A restart with duplicated admission keys cannot lift the freeze.
  await assert.rejects(worker.call("recover", token), /must differ/);
  assert.deepEqual(await worker.call("status"), frozen);
  await worker.mf.dispose();
  worker = await runtime(dir);
  await worker.call("git", "setRemote", a.commits[0]!);
  await worker.call("git", "setVerify", "approved");
  const before = Date.now();
  assert.equal(await worker.call("recover", token), "landed");
  const landed = await worker.call("status");
  assert.equal(landed.base, a.commits[0]);
  assert.equal(landed.intent, undefined);
  assert.equal(landed.frozen, undefined);
  assert.equal(landed.head, undefined);
  // Recovery never pushes. The restart reset the Git double counter.
  assert.equal(await worker.call("git", "pushCount"), 0);
  const record = await worker.call("recoveryRecord", 1);
  assert.ok(record);
  assert.deepEqual(record.proposal, a);
  assert.equal(await worker.call("recoveryRecord", 99), null);
  assert.equal(record.operator, "on-call");
  assert.equal(record.reason, "incident 42 resolved");
  assert.equal(record.version, frozen.version);
  assert.equal(record.tip, a.commits[0]);
  assert.equal(record.policy, policy);
  assert.ok(record.time >= before && record.time <= Date.now());
  // The same token cannot land twice.
  await assert.rejects(worker.call("recover", token), /not frozen/);
  // Both the landing and the audit survive another restart.
  await worker.mf.dispose();
  worker = await runtime(dir);
  assert.deepEqual(await worker.call("status"), landed);
  assert.deepEqual(await worker.call("recoveryRecord", 1), record);
  assert.equal(await worker.call("git", "pushCount"), 0);
});

test("stale or invalid recovery requests leave the branch frozen", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  const a = await frozenBranch({ call, mf });
  const frozen = await call("status");
  const claims = {
    attempt: 1,
    tip: a.commits[0]!,
    version: frozen.version,
    policy,
    reason: "incident 42 resolved",
  };
  // Invalid requests: not signed by the recovery key, wrong issuer or
  // audience, expired authorization, and not a token at all.
  await assert.rejects(
    call("recover", await recoverySign(claims, { key: review.privateKey })),
  );
  await assert.rejects(
    call("recover", await recoverySign(claims, { issuer: "review" })),
  );
  await assert.rejects(
    call("recover", await recoverySign(claims, { audience: "other/scope" })),
  );
  await assert.rejects(
    call("recover", await recoverySign(claims, { expiry: "-1m" })),
  );
  await assert.rejects(call("recover", "not a token"));
  // Stale requests: a precise mismatch with the stored freeze.
  await assert.rejects(
    call("recover", await recoverySign({ ...claims, attempt: 2 })),
    /wrong frozen attempt/,
  );
  await assert.rejects(
    call("recover", await recoverySign({ ...claims, tip: "9".repeat(40) })),
    /wrong frozen tip/,
  );
  await assert.rejects(
    call("recover", await recoverySign({ ...claims, version: 99 })),
    /stale version/,
  );
  await assert.rejects(
    call("recover", await recoverySign({ ...claims, policy: "b".repeat(64) })),
  );
  await assert.rejects(
    call("recover", await recoverySign({ ...claims, reason: "" })),
  );
  assert.deepEqual(await call("status"), frozen);
  // No refusal reached the approval check or wrote to Git.
  assert.equal(await call("git", "verifyCount"), 1);
  assert.equal(await call("git", "pushCount"), 1);
  // The branch stays recoverable after every refusal.
  await call("git", "setVerify", "approved");
  assert.equal(await call("recover", await recoverySign(claims)), "landed");
});

test("recovery needs a fresh approval and the exact tip on Git", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  const a = await frozenBranch({ call, mf });
  const frozen = await call("status");
  const token = await recoverySign({
    attempt: 1,
    tip: a.commits[0]!,
    version: frozen.version,
    policy,
    reason: "incident 42 resolved",
  });
  // A check that is not APPROVED refuses recovery.
  for (const mode of ["unavailable", "expired", "rejected"]) {
    await call("git", "setVerify", mode);
    await assert.rejects(call("recover", token), /not approved/);
    assert.deepEqual(await call("status"), frozen);
  }
  for (const mode of ["malformed", "throw"]) {
    await call("git", "setVerify", mode);
    await assert.rejects(call("recover", token), /verify/);
    assert.deepEqual(await call("status"), frozen);
  }
  // Approval alone cannot resolve an unreadable or divergent branch.
  await call("git", "setVerify", "approved");
  await call("git", "setMode", "read-throw");
  await assert.rejects(call("recover", token), /read failed/);
  assert.deepEqual(await call("status"), frozen);
  assert.equal(await call("recoveryRecord", 1), null);
  await call("git", "setMode", "accepted");
  await call("git", "setRemote", "5".repeat(40));
  await assert.rejects(call("recover", token), /divergent git/);
  assert.deepEqual(await call("status"), frozen);
  assert.equal(await call("recoveryRecord", 1), null);
  // The exact tip lands. Recovery never pushes.
  assert.equal(await call("git", "pushCount"), 1);
  await call("git", "setRemote", a.commits[0]!);
  assert.equal(await call("recover", token), "landed");
  assert.equal(await call("git", "pushCount"), 1);
  const landed = await call("status");
  assert.equal(landed.base, a.commits[0]);
  assert.equal(landed.intent, undefined);
  assert.equal(landed.frozen, undefined);
});

test("concurrent recoveries share no decision and a replay cannot land twice", async (t) => {
  let remote = base;
  let sends = 0;
  let checks = 0;
  let started!: () => void;
  let release!: () => void;
  const startedCall = new Promise<void>((resolve) => {
    started = resolve;
  });
  const blocked = new Promise<void>((resolve) => {
    release = resolve;
  });
  // Admission approves the push, confirmation freezes the branch, and the
  // first recovery blocks inside its approval check.
  const service = gitService(
    {
      async read() {
        return remote;
      },
      async push(intent) {
        sends++;
        remote = intent.tip;
        return "accepted";
      },
    },
    async () => {
      checks++;
      if (checks === 1) return "approved";
      if (checks === 2) return "rejected";
      if (checks === 3) {
        started();
        await blocked;
      }
      return "approved";
    },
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
  assert.equal(await call("admit", 1), "frozen");
  const frozen = await call("status");
  const token = await recoverySign({
    attempt: 1,
    tip: a.commits[0]!,
    version: frozen.version,
    policy,
    reason: "incident 42 resolved",
  });
  // The first recovery blocks inside the approval check.
  const first = call("recover", token);
  await startedCall;
  // A concurrent recovery lands while the first one waits.
  assert.equal(await call("recover", token), "landed");
  release();
  await assert.rejects(first, /not frozen/);
  const landed = await call("status");
  assert.equal(landed.base, a.commits[0]);
  assert.equal(landed.intent, undefined);
  assert.equal(landed.frozen, undefined);
  // One admission push. Every recovery only checked and read.
  assert.equal(sends, 1);
  assert.equal(checks, 4);
  // The spent token cannot land again.
  await assert.rejects(call("recover", token), /not frozen/);
  const record = await call("recoveryRecord", 1);
  assert.ok(record);
  assert.deepEqual(record, {
    proposal: a,
    id: 1,
    operator: "on-call",
    reason: "incident 42 resolved",
    version: frozen.version,
    tip: a.commits[0],
    time: record.time,
    policy,
  });
});

test("recovery lands only the frozen head and keeps ids monotonic", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
  const a = await call("propose", 1, proposed(1));
  await call("stage", 1, await proof(a));
  const b = await call("propose", 2, proposed(2, a.commits[0]));
  await call("stage", 2, await proof(b));
  await call("git", "setVerify", "rejected");
  assert.equal(await call("admit", 1), "frozen");
  const frozen = await call("status");
  const token = await recoverySign({
    attempt: 1,
    tip: a.commits[0]!,
    version: frozen.version,
    policy,
    reason: "incident 42 resolved",
  });
  await call("git", "setVerify", "approved");
  assert.equal(await call("recover", token), "landed");
  let landed = await call("status");
  assert.equal(landed.base, a.commits[0]);
  assert.equal(landed.head?.id, 2);
  assert.equal(landed.intent, undefined);
  assert.equal(landed.frozen, undefined);
  // The staged successor lands on the recovered base.
  assert.equal(await call("admit", 2), "landed");
  landed = await call("status");
  assert.equal(landed.base, b.commits[0]);
  assert.equal(landed.head, undefined);
  // Monotonic ids: the next proposal continues past every used id.
  const c = await call("propose", landed.version, proposed(3, b.commits[0]));
  assert.equal(c.attempt, 3);
});

test("the signed RPM run survives a lost reply, restart and publication check", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "rpm-pin-"));
  let remote = base;
  let pushes = 0;
  let available = false;
  const seen: Candidate["heads"][] = [];
  const handler = gitService(
    {
      read: async () => remote,
      push: async (intent) => {
        pushes++;
        remote = intent.tip;
        return "unknown";
      },
    },
    async (heads, _deadline, phase) => {
      seen.push(heads);
      return phase === "confirmation" && !available
        ? "unavailable"
        : "approved";
    },
  );
  const open = () => runtime(dir, verifier.publicKey, false, handler);
  let worker = await open();
  t.after(async () => {
    await worker.mf.dispose();
    await rm(dir, { recursive: true, force: true });
  });
  await worker.call("initialize");
  const plan = proposed(1);
  const heads = [{ ...plan.heads[0]!, rpmRun: 50272264387 }];
  const a = await worker.call("propose", 1, { ...plan, heads });
  const signed = await proof(a);
  const wrong = await proof({ ...a, heads: [{ ...heads[0]!, rpmRun: 501 }] });
  await assert.rejects(
    worker.call("stage", 1, { ...signed, verification: wrong.verification }),
    /mismatch/,
  );
  await worker.call("stage", 1, signed);
  assert.equal(await worker.call("admit", 1), "locked");
  await worker.mf.dispose();
  worker = await open();
  available = true;
  assert.equal(await worker.call("reconcile"), "landed");
  await worker.call("eligible", 1);
  assert.equal(pushes, 1);
  assert.ok(seen.length >= 4);
  for (const observed of seen) assert.deepEqual(observed, heads);
});

test("the writer only reads the live branch until explicitly activated", async (t) => {
  for (const mode of [null, "observe", "typo"]) {
    const { call, mf } = await runtime(
      undefined,
      verifier.publicKey,
      false,
      gitDouble(),
      testGitSecret,
      mode,
    );
    t.after(() => mf.dispose());
    assert.equal(await call("branchTip"), base);
    await assert.rejects(call("initialize"), /writer disabled/);
    await assert.rejects(call("admit", 1), /writer disabled/);
    await assert.rejects(call("prepare", 1, Date.now()), /writer disabled/);
    await assert.rejects(call("status"), /uninitialized/);
    assert.equal(await call("git", "pushCount"), 0);
  }
});

test("a failed preparation signature releases the proposal without any push", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
  await assert.rejects(
    call("landPrepared", 1, "c".repeat(40), 33),
    /signers unavailable/,
  );
  assert.equal((await call("status")).head, undefined);
  await call("git", "setRemote", "d".repeat(40));
  await assert.rejects(
    call("landPrepared", 1, "c".repeat(40), 33),
    /main moved/,
  );
  assert.equal(await call("git", "pushCount"), 0);
});

test("following a published base requires an idle unchanged queue and the exact remote", async (t) => {
  const { call, mf } = await runtime();
  t.after(() => mf.dispose());
  await call("initialize");
  const candidate = await call("propose", 1, proposed(1));
  const base = "d".repeat(40);
  await assert.rejects(call("followPublished", 2, base), /unconfirmed base/);
  await call("git", "setRemote", base);
  await assert.rejects(call("followPublished", 2, base), /queue busy/);
  await call("invalidate", candidate.attempt);
  await assert.rejects(call("followPublished", 2, base), /queue changed/);
  await call("followPublished", 3, base);
  const state = await call("status");
  assert.equal(state.base, base);
  assert.equal(state.last, 1);
  assert.equal(state.version, 4);
  assert.equal(await call("git", "pushCount"), 0);
});
