import { env } from "cloudflare:workers";
import {
  reset,
  abortAllDurableObjects,
  runInDurableObject,
} from "cloudflare:test";
import { afterEach, describe, expect, it, vi } from "vitest";
import worker from "../src/index";

const bindings = { ...env, WEBHOOK_SECRET: "local-test-only" };
const repo = { id: Number(env.REPOSITORY_ID), full_name: env.REPOSITORY };
const pr = {
  number: 146,
  state: "open",
  draft: false,
  base: { ref: "main", repo, sha: "a".repeat(40) },
  head: { repo, sha: "b".repeat(40) },
};
const fork = { ...pr, head: { ...pr.head, repo: { id: 123 } } };
const payload = {
  action: "opened",
  repository: repo,
  number: 146,
  pull_request: pr,
};

async function send(
  data: unknown = payload,
  delivery: string = crypto.randomUUID(),
  secret = bindings.WEBHOOK_SECRET,
) {
  const encoder = new TextEncoder();
  const bytes = encoder.encode(JSON.stringify(data));
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const mac = await crypto.subtle.sign("HMAC", key, bytes);
  const signature = Array.from(new Uint8Array(mac), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
  const response = await worker.fetch(
    new Request("https://worker.test/github", {
      method: "POST",
      body: bytes,
      headers: {
        "x-github-event": "pull_request",
        "x-github-delivery": delivery,
        "x-hub-signature-256": "sha256=" + signature,
        "content-length": String(bytes.byteLength),
      },
    }),
    bindings,
  );
  return [response.status, (await response.json<{ result: string }>()).result];
}
afterEach(async () => {
  vi.unstubAllGlobals();
  await reset();
});

describe("staging webhook", () => {
  it("rejects unsigned, malformed and ineligible deliveries before fetching", async () => {
    const github = vi.fn();
    vi.stubGlobal("fetch", github);
    expect(await send(payload, crypto.randomUUID(), "wrong")).toEqual([
      401,
      "unauthorized",
    ]);
    expect(await send(payload, "invalid")).toEqual([400, "invalid delivery"]);
    for (const pull_request of [
      fork,
      { ...pr, draft: true },
      { ...pr, state: "closed" },
      null,
    ]) {
      expect(await send({ ...payload, pull_request })).toEqual([
        202,
        "ignored",
      ]);
    }
    expect(github).not.toHaveBeenCalled();
  });
  it("rechecks head, base and repository and allows transient retries", async () => {
    const id = crypto.randomUUID();
    const github = vi.fn();
    vi.stubGlobal("fetch", github);
    for (const current of [
      fork,
      { ...pr, head: { ...pr.head, sha: "c".repeat(40) } },
      { ...pr, base: { ...pr.base, sha: "d".repeat(40) } },
    ]) {
      github.mockImplementationOnce(async () => Response.json(current));
      expect(await send(payload, id)).toEqual([202, "stale"]);
    }
    github.mockImplementationOnce(
      async () =>
        new Response(null, {
          status: 403,
          headers: { "x-ratelimit-remaining": "0" },
        }),
    );
    expect(await send(payload, id)).toEqual([503, "rate-limited"]);
    github.mockImplementationOnce(async () => Response.json(pr));
    expect(await send(payload, id)).toEqual([200, "observed"]);
  });
  it("commits one observation for racing deliveries and fences both replay keys", async () => {
    const github = vi.fn(async () => Response.json(pr));
    vi.stubGlobal("fetch", github);
    const id = crypto.randomUUID();
    const results = await Promise.all([send(payload, id), send(payload, id)]);
    expect(results.sort()).toEqual([
      [200, "duplicate"],
      [200, "observed"],
    ]);
    await abortAllDurableObjects();
    github.mockClear();
    expect(await send(payload)).toEqual([200, "duplicate"]);
    expect(await send({ ...payload, action: "reopened" }, id)).toEqual([
      200,
      "duplicate",
    ]);
    expect(github).not.toHaveBeenCalled();
    const count = await runInDurableObject(
      env.DELIVERIES.getByName(env.REPOSITORY_ID),
      (_, ctx) =>
        ctx.storage.sql.exec("SELECT count(*) AS n FROM observations").one().n,
    );
    expect(count).toBe(1);
  });
});
