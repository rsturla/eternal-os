import assert from "node:assert/strict";
import { test } from "node:test";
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
            REVIEW: "review",
            VERIFIER: "verifier",
          },
          script: `
 export default {async fetch(req,env){
 const input=await req.json();
 try {
 const v=env.VALIDATOR;
 switch(new URL(req.url).pathname){
 case "/writer":return Response.json(await env.WRITER.rehearsePrepared(3,input.commits[0],4));
 case "/rehearse":return Response.json(await v.rehearse(input));
 case "/replay":await v.stage(input.attempt,{review:await env.REVIEW.attest(input,true),verification:await env.VERIFIER.attest(input,true)});break;
 case "/stage":await v.attest(input);break;
 case "/ready":await v.ready(input.attempt);break;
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
            GIT: async (req: Request) => {
              assert.equal(req.url, "http://git.internal/read");
              return Response.json((++reads === 4 ? "e" : "a").repeat(40));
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
          name: "evidence",
          script: `import {WorkerEntrypoint} from "cloudflare:workers";
 export default class Evidence extends WorkerEntrypoint{
 async check(input,role){return {...input,attempt:input.attempt===3?4:input.attempt,root:"a".repeat(64),snapshot:(input.attempt===2&&role==="review"?"e":"d").repeat(64)}}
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
  assert.equal((await call("stage")).status, 200);
  assert.equal((await call("ready")).status, 200);
});
