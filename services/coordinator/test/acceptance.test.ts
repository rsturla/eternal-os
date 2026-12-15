import { sha256Hex } from "../src/sha256";
import { env } from "cloudflare:workers";
import { reset, runDurableObjectAlarm } from "cloudflare:test";
import { afterEach, expect, it, vi } from "vitest";
import { acceptance } from "../src/acceptance";
import { canonical, digest, read } from "../src/identity";
import { verifyRunner } from "../src/github/oidc";

vi.mock(import("../src/github/oidc"), async (original) => ({
  ...(await original()),
  verifyRunner: vi.fn(),
}));
afterEach(async () => {
  vi.resetAllMocks();
  await reset();
});

const sha = "a".repeat(40);
const work = "b".repeat(64);
const key = "shadow/v1/sha256/" + work;
const url = `https://${"c".repeat(32)}.r2.cloudflarestorage.com/eternal-build-staging/${key}?X-Amz-Signature=test`;

async function fixture(ttl = 600, link = url) {
  const assignment = canonical({
    schema: "assignment/v1",
    work,
    revision: await sha256Hex(new TextEncoder().encode(`fixture:${sha}:12`)),
    attempt: "0".repeat(32),
    expires: String(Math.floor(Date.now() / 1000) + ttl),
  });
  const id = await digest(read(assignment));
  const body = JSON.stringify({ assignment, urls: { [key]: link } });
  return (role: "offer" | "claim", value = id) =>
    acceptance(
      new Request("https://worker.test/", {
        method: "POST",
        headers: {
          authorization: "Bearer jwt",
          "x-assignment": value,
          "content-length": String(body.length),
        },
        ...(role === "offer" ? { body } : {}),
      }),
      { ...env, WEBHOOK_SECRET: "test", ACCEPTANCE_SHA: sha },
      role,
    );
}
it("hands one batch to one matching run and consumes it atomically", async () => {
  const call = await fixture();
  vi.mocked(verifyRunner).mockResolvedValue("12");
  expect((await call("offer")).status).toBe(201);
  vi.mocked(verifyRunner).mockResolvedValueOnce("13");
  expect((await call("claim")).status).toBe(409);
  expect((await call("claim", "d".repeat(64))).status).toBe(409);
  const responses = await Promise.all([call("claim"), call("claim")]);
  expect(responses.map((r) => r.status).sort()).toEqual([200, 409]);
  const claimed = responses.find((r) => r.ok)!;
  expect(claimed.headers.get("cache-control")).toBe("no-store");
  expect(await claimed.json()).toEqual({ [key]: url });
  expect((await call("offer")).status).toBe(409);
});
it("removes abandoned grants and rejects invalid offers", async () => {
  vi.mocked(verifyRunner)
    .mockRejectedValueOnce(new Error())
    .mockResolvedValue("12");
  const call = await fixture();
  expect((await call("offer")).status).toBe(403);
  for (const invalid of [
    await fixture(-1),
    await fixture(1000),
    await fixture(500, "https://example.org"),
  ])
    expect((await invalid("offer")).status).toBe(400);
  expect((await call("offer", "f".repeat(64))).status).toBe(400);
  expect((await call("offer")).status).toBe(201);
  await runDurableObjectAlarm(env.DELIVERIES.getByName(`acceptance:${sha}:12`));
  expect((await call("claim")).status).toBe(409);
});
