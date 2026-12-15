import { env } from "cloudflare:workers";
import { reset } from "cloudflare:test";
import { afterEach, expect, it, vi } from "vitest";
import { replay } from "../src/probe";
import { canonical } from "../src/identity";
import { sha256Hex } from "../src/sha256";
import { verifyRunner } from "../src/github/oidc";

vi.mock(import("../src/github/oidc"), async (original) => ({
  ...(await original()),
  verifyRunner: vi.fn(),
}));
afterEach(async () => {
  vi.unstubAllGlobals();
  vi.resetAllMocks();
  await reset();
});

const run = async (expired = false, now = Math.floor(Date.now() / 1000)) => {
  const work = await sha256Hex(new TextEncoder().encode("fixture"));
  const assignment = canonical({
    schema: "assignment/v1",
    revision: "b".repeat(64),
    work,
    attempt: "a".repeat(32),
    expires: String(now + (expired ? -1 : 300)),
  });
  const url = `https://${"a".repeat(32)}.r2.cloudflarestorage.com/eternal-build-staging/shadow/v1/sha256/${work}`;
  return replay(
    new Request("https://worker.test/staging/replay", {
      method: "POST",
      headers: { authorization: "Bearer test" },
    }),
    {
      ...env,
      WEBHOOK_SECRET: "test",
      STAGING_PROBE: JSON.stringify({
        sha: "c".repeat(40),
        assignment,
        url,
        size: 7,
      }),
    },
  );
};

it("never fetches bytes for unauthorized or expired attempts", async () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  vi.mocked(verifyRunner)
    .mockRejectedValueOnce(new Error("invalid"))
    .mockResolvedValue("123");
  expect((await run()).status).toBe(403);
  expect((await run(true)).status).toBe(403);
  expect(fetch).not.toHaveBeenCalled();
});

it("does not consume a corrupt result and permits a single verified read", async () => {
  vi.mocked(verifyRunner).mockResolvedValue("123");
  const fetch = vi.fn(
    async () => new Response("fixture", { headers: { "content-length": "7" } }),
  );
  fetch.mockImplementationOnce(
    async () => new Response("corrupt", { headers: { "content-length": "7" } }),
  );
  vi.stubGlobal("fetch", fetch);
  expect((await run()).status).toBe(502);
  const now = Math.floor(Date.now() / 1000);
  const results = await Promise.all([run(false, now), run(false, now)]);
  expect(results.map((r) => r.status).sort()).toEqual([200, 409]);
  expect(await results.find((r) => r.status === 200)?.text()).toBe("fixture");
  fetch.mockClear();
  expect((await run(false, now)).status).toBe(409);
  expect(fetch).not.toHaveBeenCalled();
});
