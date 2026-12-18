import assert from "node:assert/strict";
import { test } from "node:test";
import { decodeJwt } from "jose";
import { build } from "esbuild";
import { convertV4MiniflareOptions, Miniflare, Log, LogLevel } from "miniflare";
import { generateKeyPairSync } from "node:crypto";

async function bundle(name: string) {
  const result = await build({
    entryPoints: ["src/" + name + ".ts"],
    bundle: true,
    write: false,
    external: ["cloudflare:workers"],
    format: "esm",
    platform: "browser",
  });
  return result.outputFiles[0]!.text;
}
function keys() {
  return generateKeyPairSync("ec", {
    namedCurve: "prime256v1",
    privateKeyEncoding: { type: "pkcs8", format: "pem" },
    publicKeyEncoding: { type: "spki", format: "pem" },
  });
}
test("private rehearsal verifies both signers without staging or issuing usable admission proofs", async (t) => {
  const [validator, signer, writer] = await Promise.all([
    bundle("validator"),
    bundle("production-signer"),
    bundle("writer"),
  ]);
  const review = keys(),
    verifier = keys();
  const config = { SCOPE: "test/main", POLICY: "c".repeat(64) };
  const common = { modules: true as const, compatibilityDate: "2026-06-01" };
  let reads = 0;
  let pushes = 0,
    remote = "a".repeat(40);
  let refreshes = 0;
  const mf = new Miniflare({
    ...convertV4MiniflareOptions({
      log: new Log(LogLevel.NONE),
      workers: [
        {
          ...common,
          name: "driver",
          serviceBindings: {
            VALIDATOR: "validator",
            WRITER: "writer",
            ACTIVE: "active",
            REVIEW: "review",
            VERIFIER: "verifier",
          },
          script: `
 export default {async fetch(req,env){
 const input=await req.json();
 try {
 const v=env.VALIDATOR;
 switch(new URL(req.url).pathname){
 case "/initialize":await env.ACTIVE.initialize();break;
 case "/status":return Response.json(await env.ACTIVE.status());
 case "/writer":return Response.json(await env.WRITER.rehearsePrepared(3,input.commits[0],4));
 case "/rehearse":return Response.json(await v.rehearse(input));
 case "/replay":await v.stage(input.attempt,{review:await env.REVIEW.attest(input,true),verification:await env.VERIFIER.attest(input,true)});break;
 case "/stage":await v.attest(input);break;
 case "/ready":return Response.json(await v.ready(input.attempt));
 default:throw Error();
 }
 return Response.json(true);
 }catch{return new Response(null,{status:409})}
 }}`,
        },
        {
          ...common,
          name: "writer",
          script: writer,
          bindings: {
            ...config,
            GIT_SECRET: "a".repeat(64),
            WRITER_MODE: "observe",
          },
          serviceBindings: {
            VALIDATOR: "validator",
            EVIDENCE: "evidence",
            GIT: async (req: Request) => {
              assert.equal(req.url, "http://git.internal/read");
              return Response.json((++reads === 4 ? "e" : "a").repeat(40));
            },
          },
        },
        {
          ...common,
          name: "active",
          script: writer,
          bindings: {
            ...config,
            GIT_SECRET: "a".repeat(64),
            WRITER_MODE: "active",
            REVIEW_KEY: review.publicKey,
            VERIFIER_KEY: verifier.publicKey,
          },
          durableObjects: {
            QUEUE: { className: "MergeQueue", useSQLite: true },
          },
          serviceBindings: {
            VALIDATOR: "validator",
            EVIDENCE: "evidence",
            UPDATER: { name: "updater" },
            GIT: async (req: Request) => {
              switch (new URL(req.url).pathname) {
                case "/read":
                  return Response.json(remote);
                case "/verify":
                  return Response.json("approved");
                case "/push": {
                  const body = (await req.json()) as {
                    tip: string;
                    parent: string;
                    heads: unknown;
                  };
                  assert.equal(body.parent, remote);
                  assert.deepEqual(body.heads, [
                    { pr: 3, head: "b".repeat(40), rpmRun: 4 },
                  ]);
                  if (++pushes === 1) return Response.json("unavailable");
                  remote = body.tip;
                  return Response.json("unknown");
                }
                default:
                  throw Error();
              }
            },
          },
        },
        {
          ...common,
          name: "validator",
          script: validator,
          bindings: {
            ...config,
            REVIEW_KEY: review.publicKey,
            VERIFIER_KEY: verifier.publicKey,
          },
          durableObjects: {
            VALIDATIONS: { className: "Validation", useSQLite: true },
          },
          r2Buckets: ["PRIMARY", "MIRROR"],
          serviceBindings: { REVIEW: "review", VERIFIER: "verifier" },
        },
        ...[
          ["review", review.privateKey],
          ["verifier", verifier.privateKey],
        ].map(([role, key]) => ({
          ...common,
          name: role!,
          script: signer,
          bindings: { ...config, ROLE: role!, SIGNING_KEY: key! },
          serviceBindings: { EVIDENCE: "evidence" },
        })),
        {
          ...common,
          name: "updater",
          serviceBindings: {
            COUNT: async () => {
              refreshes++;
              return new Response();
            },
          },
          script: `import {WorkerEntrypoint} from "cloudflare:workers";
          export default class Updater extends WorkerEntrypoint{async refresh(){await this.env.COUNT.fetch("https://test/count")}}`,
        },
        {
          ...common,
          name: "evidence",
          script: `import {WorkerEntrypoint} from "cloudflare:workers";
 globalThis.updates=0;export default class Evidence extends WorkerEntrypoint{
 async next(mode){if(mode==="active"&&globalThis.updates++<2)return {refresh:{pr:3,head:"f".repeat(40),comment:"cmd"}};if(mode!=="observe"&&mode!=="active")throw Error();return {pr:3,head:"b".repeat(40),base:"c".repeat(40),rpmRun:4,commits:["f".repeat(40),"b".repeat(40)]}}
 async check(input,role,rehearsal){return {...input,attempt:input.attempt===3?4:input.attempt,root:"a".repeat(64),snapshot:(input.attempt===2&&role==="review"&&rehearsal?"e":"d").repeat(64)}}
 }`,
        },
      ],
    }),
  });
  t.after(() => mf.dispose());
  const head = "b".repeat(40);
  const call = (path: string, attempt = 1) =>
    mf.dispatchFetch("https://test/" + path, {
      method: "POST",
      body: JSON.stringify({
        attempt,
        policy: config.POLICY,
        parent: "a".repeat(40),
        heads: [{ pr: 3, head, rpmRun: 4 }],
        commits: [head],
      }),
    });
  assert.deepEqual(await (await call("writer")).json(), {
    parent: "a".repeat(40),
    root: "a".repeat(64),
    snapshot: "d".repeat(64),
  });
  assert.equal((await call("writer")).status, 409);
  assert.equal(reads, 4);
  const scheduled = async (workerName: string) => {
    const worker = (await mf.getWorker(workerName)) as unknown as {
      scheduled(event: {
        scheduledTime: Date;
        cron: string;
      }): Promise<{ outcome: string }>;
    };
    const result = await worker.scheduled({
      scheduledTime: new Date(),
      cron: "* * * * *",
    });
    assert.equal(result.outcome, "ok");
  };
  await scheduled("writer");
  assert.equal(reads, 6);
  assert.deepEqual(await (await call("rehearse")).json(), {
    root: "a".repeat(64),
    snapshot: "d".repeat(64),
  });
  for (const attempt of [2, 3])
    assert.equal((await call("rehearse", attempt)).status, 409);
  assert.equal((await call("replay")).status, 409);
  assert.equal((await call("ready")).status, 409);
  for (const bucket of ["PRIMARY", "MIRROR"])
    assert.equal(
      (await (await mf.getR2Bucket(bucket, "validator")).list()).objects.length,
      0,
    );
  assert.equal((await call("initialize")).status, 200);
  await scheduled("active");
  await scheduled("active");
  assert.equal(refreshes, 1);
  assert.equal(pushes, 0);
  assert.equal((await call("ready")).status, 409);
  remote = "c".repeat(40); // A GitHub queue release advanced the confirmed base.
  await scheduled("active");
  assert.equal(pushes, 1);
  await scheduled("active");
  assert.equal(pushes, 2);
  assert.equal(
    ((await (await call("status")).json()) as { base: string }).base,
    head,
  );
  assert.equal(remote, head);
  await scheduled("active");
  assert.equal(pushes, 2);
  assert.equal((await call("ready")).status, 200);
  const proof = (await (await call("ready", 2)).json()) as {
    review: string;
    verification: string;
  };
  for (const token of [proof.review, proof.verification]) {
    assert.deepEqual(
      (decodeJwt(token).admission as { commits: string[] }).commits,
      ["f".repeat(40), head],
    );
  }
});
