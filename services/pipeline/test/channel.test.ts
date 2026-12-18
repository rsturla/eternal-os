import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import { convertV4MiniflareOptions, Miniflare } from "miniflare";
import {
  pinRelease,
  pinRepository,
  releasePath,
  verifyPointer,
} from "../src/channel.ts";
import {
  channelClient,
  channelWorker,
  tickPublisher,
} from "./channel-runtime.ts";

const rpm = (attempt: number) => "rpm-" + attempt;
const hash = (data: string) => createHash("sha256").update(data).digest("hex");
const files = (attempt: number) => [
  {
    path: "basesystem-12-" + attempt + ".eternal.noarch.rpm",
    body: Buffer.from(rpm(attempt)).toString("base64"),
  },
  {
    path: "repodata/repomd.xml",
    body: Buffer.from("<repomd>" + attempt + "</repomd>").toString("base64"),
  },
];

async function fixture(t: TestContext) {
  const dir = await mkdtemp(join(tmpdir(), "release-channel-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const { worker, publicKey } = await channelWorker();
  let current = 1;
  function start() {
    return new Miniflare({
      ...convertV4MiniflareOptions({
        workers: [
          {
            name: "driver",
            modules: true,
            compatibilityDate: "2026-06-01",
            serviceBindings: {
              PUBLISHER: "publisher",
              READER: { name: "publisher", entrypoint: "ReleaseReader" },
            },
            script: `export default {async fetch(req,env){
        if(new URL(req.url).pathname!=="/")return env.READER.fetch(req);
        if(req.method==="GET")return Response.json(await env.READER.current());
        const [method,...args]=await req.json();
        try{return Response.json(await env.PUBLISHER[method.slice(8)](...args)??null)}
        catch(e){return new Response(e.message,{status:409})}
      }}`,
          },
          worker,
          {
            name: "writer",
            modules: true,
            compatibilityDate: "2026-06-01",
            serviceBindings: {
              CHECK: async () =>
                Response.json({
                  attempt: current,
                  snapshot: hash(rpm(current)),
                }),
            },
            script: `import {WorkerEntrypoint} from "cloudflare:workers";
        export class ReleaseGate extends WorkerEntrypoint {
          async releaseState(){const id=(await (await this.env.CHECK.fetch("http://check")).json()).attempt;return {confirmed:id||null,firstOpen:id+1,blocked:false};}
          async eligible(id) {
            const data=await (await this.env.CHECK.fetch("http://check")).json();
            if(data.attempt!==id)throw new Error("unconfirmed");
            return {...data,commits:[String(id).repeat(40)]};
          }
        }`,
          },
        ],
      }),
      resourcePersistencePath: dir,
    });
  }
  let mf = start();
  t.after(() => mf.dispose());
  const channel = channelClient(
    async <T>(method: string, ...args: unknown[]) => {
      const response = await mf.dispatchFetch("http://driver/", {
        method: "POST",
        body: JSON.stringify([method, ...args]),
      });
      if (!response.ok) throw new Error(await response.text());
      return (await response.json()) as T;
    },
  );
  return {
    channel,
    tick: () => tickPublisher(mf),
    current: async () => (await mf.dispatchFetch("http://driver/")).json(),
    publicKey,
    land: (id: number) => {
      current = id;
    },
    restart: async () => {
      await mf.dispose();
      mf = start();
    },
    file: (path: string, method = "GET") =>
      mf.dispatchFetch("http://driver/" + path, { method }),
    primary: () => mf.getR2Bucket("PRIMARY", "publisher"),
    mirror: () => mf.getR2Bucket("MIRROR", "publisher"),
  };
}

test("an interrupted upload resumes across restarts and a lost reply never advances twice", async (t) => {
  const { channel, current, publicKey, restart, mirror } = await fixture(t);
  const id = await channel.begin(0, 1, files(1));
  const pending = (await channel.status()).pending!;
  const path = releasePath(pending.files, "repodata/repomd.xml");
  await (await mirror()).put(path, "corrupt");
  await assert.rejects(channel.resume(id), /corrupt/);
  assert.equal(await current(), null);
  await restart();
  assert.equal((await channel.status()).pending?.operation, id);
  assert.equal(
    await (await mirror()).get(path).then((value) => value?.text()),
    "corrupt",
  );
  await (await mirror()).delete(path);
  const [first, second] = await Promise.all([
    channel.resume(id),
    channel.resume(id),
  ]);
  assert.equal(first, second);
  const signed = await verifyPointer(first, publicKey, "test", 1);
  assert.equal(signed.generation, 1);
  assert.equal(signed.snapshot, hash(rpm(1)));
  await restart();
  assert.equal(await channel.resume(id), first);
  assert.equal(await current(), first);
  assert.deepEqual(await channel.status(), {
    generation: 1,
    current: first,
    pending: null,
  });
  await assert.rejects(verifyPointer(first, publicKey, "other", 1));
  await assert.rejects(verifyPointer(first, publicKey, "test", 2));
  await assert.rejects(verifyPointer("bad." + first, publicKey, "test", 1));
});

test("stale, conflicting or revoked publication leaves the previous generation visible", async (t) => {
  const { channel, land } = await fixture(t);
  await assert.rejects(channel.begin(0, 2, files(2)), /unconfirmed/);
  await assert.rejects(channel.begin(0, 1, files(2)), /wrong release RPM/);
  await assert.rejects(
    channel.begin(0, 1, [...files(1), files(1)[0]!]),
    /invalid repository/,
  );
  await assert.rejects(
    channel.begin(0, 1, [...files(1), { path: "../escape", body: "YQ==" }]),
  );
  const first = await channel.resume(await channel.begin(0, 1, files(1)));
  land(2);
  await assert.rejects(channel.begin(0, 2, files(2)), /stale/);
  const id = await channel.begin(1, 2, files(2));
  await assert.rejects(channel.begin(1, 2, files(2)), /busy/);
  land(3);
  await assert.rejects(channel.resume(id), /unconfirmed/);
  assert.equal((await channel.status()).current, first);
  await channel.cancel(id);
  const next = await channel.begin(1, 3, files(3));
  await assert.rejects(channel.resume(id));
  await assert.rejects(channel.cancel(id));
  assert.equal((await channel.status()).pending?.operation, next);
});

test("rollback requires a complete historical release and issues a new signed generation", async (t) => {
  const { channel, publicKey, land, mirror, restart } = await fixture(t);
  const first = await verifyPointer(
    await channel.resume(await channel.begin(0, 1, files(1))),
    publicKey,
    "test",
    1,
  );
  const reader = await pinRelease(
    (await channel.status()).current!,
    publicKey,
    "test",
    1,
    async (key) => {
      const object = await (await mirror()).get(key);
      return object ? object.arrayBuffer() : null;
    },
  );
  land(2);
  const second = await channel.resume(await channel.begin(1, 2, files(2)));
  await assert.rejects(channel.rollback(2, 2));
  await assert.rejects(channel.rollback(3, 1));
  const path = releasePath(first.files, first.files[0]!.path);
  assert.equal(
    Buffer.from(await reader.file(first.files[0]!.path)).toString(),
    rpm(1),
  );
  await assert.rejects(reader.file("unlisted"), /outside release/);
  await (await mirror()).delete(path);
  await assert.rejects(reader.file(first.files[0]!.path), /missing/);
  const id = await channel.rollback(2, 1);
  await assert.rejects(channel.resume(id), /missing/);
  assert.equal((await channel.status()).current, second);
  await restart();
  await (await mirror()).put(path, rpm(1));
  const third = await verifyPointer(
    await channel.resume(id),
    publicKey,
    "test",
    3,
  );
  assert.equal(third.generation, 3);
  assert.equal(third.rollbackOf, 1);
  assert.deepEqual(third.files, first.files);
  assert.equal(third.tip, first.tip);
});

test("cron discovers a missed landing after restart and converges with a simultaneous notification", async (t) => {
  const { channel, land, tick, restart, publicKey } = await fixture(t);
  land(0);
  await channel.stage(1, hash(rpm(1)), files(1));
  await channel.stage(1, hash(rpm(1)), files(1).reverse());
  await assert.rejects(channel.stage(1, hash(rpm(2)), files(2)), /conflicting/);
  await tick();
  assert.equal((await channel.status()).current, null);
  land(1);
  await restart();
  await Promise.all([tick(), channel.reconcile()]);
  await tick();
  const state = await channel.status();
  assert.equal(state.generation, 1);
  assert.equal(
    (await verifyPointer(state.current!, publicKey, "test", 1)).attempt,
    1,
  );
  await assert.rejects(channel.stage(1, hash(rpm(1)), files(1)), /retired/);
});

test("an interrupted upload retries on schedule and a newer confirmed attempt supersedes stale work", async (t) => {
  const { channel, land, mirror, restart, tick, publicKey } = await fixture(t);
  await channel.stage(1, hash(rpm(1)), files(1));
  const path = "releases/sha256/" + hash(rpm(1));
  await (await mirror()).put(path, "bad");
  await assert.rejects(channel.reconcile(), /corrupt/);
  await restart();
  await (await mirror()).delete(path);
  await tick();
  assert.equal((await channel.status()).generation, 1);
  land(2);
  const old = await channel.begin(1, 2, files(2));
  await channel.stage(3, hash(rpm(3)), files(3));
  land(3);
  await tick();
  await assert.rejects(channel.resume(old));
  assert.equal(
    (
      await verifyPointer(
        (await channel.status()).current!,
        publicKey,
        "test",
        2,
      )
    ).attempt,
    3,
  );
});

test("scheduled reconciliation respects cancellation and manual rollback", async (t) => {
  const { channel, land, tick } = await fixture(t);
  for (const id of [1, 2]) {
    land(id);
    await channel.stage(id, hash(rpm(id)), files(id));
    await tick();
  }
  const rollback = await channel.rollback(2, 1);
  await assert.rejects(
    channel.stage(3, hash(rpm(3)), files(3)),
    /rollback in progress/,
  );
  await tick();
  assert.equal((await channel.status()).pending?.operation, rollback);
  const rolledBack = await channel.resume(rollback);
  await tick();
  assert.equal((await channel.status()).current, rolledBack);
  land(3);
  await channel.stage(3, hash(rpm(3)), files(3));
  const id = await channel.begin(3, 3, files(3));
  await channel.cancel(id);
  await tick();
  assert.equal((await channel.status()).current, rolledBack);
  assert.equal((await channel.status()).pending, null);
});

test("the private reader pins published generations across switches and restart", async (t) => {
  const { channel, file, land, restart, publicKey } = await fixture(t);
  const path = "generations/1/repodata/repomd.xml";
  const id = await channel.begin(0, 1, files(1));
  assert.equal((await file("current")).status, 404);
  assert.equal((await file(path)).status, 404);
  const first = await channel.resume(id);
  const current = await file("current");
  assert.equal(current.headers.get("cache-control"), "no-store");
  assert.equal(await current.text(), first);
  const pointer = await verifyPointer(first, publicKey, "test", 1);
  land(2);
  await channel.resume(await channel.begin(1, 2, files(2)));
  await restart();
  assert.equal(await (await file(path)).text(), "<repomd>1</repomd>");
  assert.equal(
    await (await file("generations/2/repodata/repomd.xml")).text(),
    "<repomd>2</repomd>",
  );
  const head = await file(path, "HEAD");
  assert.equal(head.status, 200);
  assert.equal(await head.text(), "");
  assert.equal(
    head.headers.get("etag"),
    '"' + hash("<repomd>1</repomd>") + '"',
  );
  assert.equal((await file(path, "POST")).status, 405);
  for (const name of [
    "generations/01/repodata/repomd.xml",
    "generations/1/unknown",
    path + "?alt",
    releasePath(pointer.files, "repodata/repomd.xml"),
    "generations/3/repodata/repomd.xml",
  ])
    assert.equal((await file(name)).status, 404);
});

test("the reader verifies each copy and refuses corrupt fallback bytes", async (t) => {
  const { channel, file, primary, mirror } = await fixture(t);
  await channel.resume(await channel.begin(0, 1, files(1)));
  const name = "generations/1/" + files(1)[0]!.path;
  const key = "releases/sha256/" + hash(rpm(1));
  await (await primary()).put(key, "bad");
  assert.equal(await (await file(name)).text(), rpm(1));
  await (await primary()).delete(key);
  assert.equal(await (await file(name)).text(), rpm(1));
  await (await mirror()).put(key, "bad");
  const response = await file(name);
  assert.equal(response.status, 503);
  assert.equal(await response.text(), "");
  assert.equal((await file(name, "HEAD")).status, 503);
});

test("a consumer rejects stale pointers, redirects and substituted bytes", async (t) => {
  const { channel, publicKey, land } = await fixture(t);
  let token = await channel.resume(await channel.begin(0, 1, files(1)));
  let reply = new Response("tampered");
  const calls: string[] = [];
  const binding = {
    fetch: async (input: RequestInfo | URL, init?: RequestInit) => {
      assert.equal(init?.redirect, "manual");
      const url = new URL(String(input));
      calls.push(url.pathname);
      return url.pathname === "/current" ? new Response(token) : reply;
    },
  };
  await assert.rejects(pinRepository(binding, publicKey, "test", 2), /stale/);
  const pinned = await pinRepository(binding, publicKey, "test", 1);
  land(2);
  token = await channel.resume(await channel.begin(1, 2, files(2)));
  await assert.rejects(pinned.file("../secret"), /outside release/);
  assert.deepEqual(calls, ["/current", "/current"]);
  const path = files(1)[0]!.path;
  await assert.rejects(pinned.file(path), /corrupt/);
  reply = Response.redirect("https://example.invalid/");
  await assert.rejects(pinned.file(path), /missing/);
  reply = new Response(rpm(1));
  assert.equal(Buffer.from(await pinned.file(path)).toString(), rpm(1));
  assert.deepEqual(calls.slice(2), Array(3).fill("/generations/1/" + path));
});
