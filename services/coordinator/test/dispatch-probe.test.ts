import { env } from "cloudflare:workers";
import { abortAllDurableObjects, reset } from "cloudflare:test";
import { afterEach, expect, it, vi } from "vitest";
import { dispatchProbe } from "../src/dispatch-probe";
import { verifyRunner } from "../src/github/oidc";

vi.mock(import("../src/github/oidc"), async (original) => ({
  ...(await original()),
  verifyRunner: vi.fn(),
}));
const sha = "a".repeat(40);
const bindings = { ...env, WEBHOOK_SECRET: "local", DISPATCH_PROBE_SHA: sha };
function send(assignment: string, deploy = sha) {
  return dispatchProbe(
    new Request("https://worker.test/staging/dispatch", {
      method: "POST",
      headers: { "x-assignment": assignment, authorization: "Bearer example" },
    }),
    { ...bindings, DISPATCH_PROBE_SHA: deploy },
  );
}
afterEach(async () => {
  vi.resetAllMocks();
  await reset();
});

it("reuses the saved fixture assignment across eviction and fences a second run", async () => {
  const auth = vi.mocked(verifyRunner).mockResolvedValue("11");
  const { assignment } = await (
    await send("prepare")
  ).json<{ assignment: string }>();
  expect(assignment).toMatch(/^[a-f0-9]{64}$/);
  await abortAllDurableObjects();
  expect(await (await send("prepare")).json()).toEqual({ assignment });
  auth.mockResolvedValue("12");
  expect((await send(assignment)).status).toBe(200);
  expect((await send(assignment)).status).toBe(200);
  auth.mockResolvedValue("13");
  expect((await send(assignment)).status).toBe(409);
  expect((await send(assignment, "b".repeat(40))).status).toBe(409);
});

it("rejects disabled and unauthenticated probes before touching the journal", async () => {
  expect((await send("prepare", "disabled")).status).toBe(404);
  expect((await send("invalid")).status).toBe(400);
  expect(verifyRunner).not.toHaveBeenCalled();
  vi.mocked(verifyRunner).mockRejectedValueOnce(new Error("invalid"));
  expect((await send("prepare")).status).toBe(403);
});
