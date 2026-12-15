import { env } from "cloudflare:workers";
import { exportPKCS8, generateKeyPair } from "jose";
import { afterEach, expect, it, vi } from "vitest";
import { reportObservation } from "../src/github/checks";

const revision = { number: 146, head: "b".repeat(40), base: "a".repeat(40) };
const tip = "c".repeat(40);
afterEach(() => {
  vi.unstubAllGlobals();
});

async function setup() {
  const { privateKey } = await generateKeyPair("RS256", { extractable: true });
  const app = {
    ...env,
    APP_ID: "123",
    INSTALLATION_ID: "456",
    APP_PRIVATE_KEY: await exportPKCS8(privateKey),
    WEBHOOK_SECRET: "test",
  };
  const writes: string[] = [];
  const runs: Record<string, unknown>[] = [];
  let loseResponse = true;
  const github = vi.fn(async (url: string, init: RequestInit) => {
    if (url.endsWith("/access_tokens")) {
      expect(JSON.parse(String(init.body))).toEqual({
        repository_ids: [Number(env.REPOSITORY_ID)],
        permissions: { checks: "write" },
      });
      return Response.json({
        token: "single-repo",
        permissions: { checks: "write", metadata: "read" },
      });
    }
    expect(init.redirect).toBe("manual");
    expect(new Headers(init.headers).get("authorization")).toBe(
      "Bearer single-repo",
    );
    if (!init.method) {
      expect(url).toContain("/commits/" + revision.head + "/check-runs?");
      return Response.json({ total_count: runs.length, check_runs: runs });
    }
    writes.push(init.method);
    const body = JSON.parse(String(init.body));
    expect(body.status).toBe("completed");
    expect(body.conclusion).toBe("neutral");
    const saved = {
      id: 71,
      app: { slug: "eternal-os-build-staging" },
      ...(init.method === "PATCH" && runs[0]),
      ...body,
    };
    if (init.method === "POST") runs.push(saved);
    else {
      expect(url.endsWith("/check-runs/71")).toBe(true);
      runs[0] = saved;
    }
    if (loseResponse) {
      loseResponse = false;
      throw new Error("lost response");
    }
    return Response.json(saved);
  });
  vi.stubGlobal("fetch", github);
  return {
    runs,
    writes,
    send: (base: string, current = true) =>
      reportObservation(app, revision, base, () => current),
  };
}

it("reconciles an uncertain POST and updates the same neutral report on a base change", async () => {
  const { send, writes } = await setup();
  await expect(send(revision.base)).rejects.toThrow("lost response");
  expect(await send(revision.base)).toBe(71);
  expect(await send(tip)).toBe(71);
  expect(writes).toEqual(["POST", "PATCH"]);
});

it("fences superseded and ambiguous reports", async () => {
  const { send, writes, runs } = await setup();
  expect(await send(tip, false)).toBeUndefined();
  expect(writes).toHaveLength(0);
  await expect(send(tip)).rejects.toThrow("lost response");
  runs.push({ ...runs[0], id: 72 });
  await expect(send(tip)).rejects.toThrow("Ambiguous");
  expect(writes).toEqual(["POST"]);
});

it("never updates a report belonging to a different app", async () => {
  const { send, writes, runs } = await setup();
  await expect(send(tip)).rejects.toThrow("lost response");
  runs[0] = { ...runs[0], app: { slug: "another-app" }, id: 99 };
  expect(await send(tip)).toBe(71);
  expect(writes).toEqual(["POST", "POST"]);
});
