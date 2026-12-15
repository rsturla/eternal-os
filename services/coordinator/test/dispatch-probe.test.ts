import {
  dispatchFixture,
  DispatchPreflightError,
} from "../src/github/dispatch";
vi.mock(import("../src/github/dispatch"), async (original) => ({
  ...(await original()),
  dispatchFixture: vi.fn(),
}));
import { env } from "cloudflare:workers";
import {
  abortAllDurableObjects,
  reset,
  runInDurableObject,
} from "cloudflare:test";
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

it("deduplicates dispatch across a restart and binds the returned run", async () => {
  vi.mocked(verifyRunner).mockResolvedValue("11");
  vi.mocked(dispatchFixture).mockResolvedValue("72");
  const result = await (
    await send("launch")
  ).json<{ assignment: string; run: string }>();
  expect(result.run).toBe("72");
  await abortAllDurableObjects();
  expect(await (await send("launch")).json()).toEqual(result);
  expect(dispatchFixture).toHaveBeenCalledTimes(1);
  expect((await send(result.assignment)).status).toBe(409);
  vi.mocked(verifyRunner).mockResolvedValue("72");
  expect((await send(result.assignment)).status).toBe(200);
});

it("handles an ambiguous dispatch without submitting another run", async () => {
  vi.mocked(verifyRunner).mockResolvedValue("11");
  vi.mocked(dispatchFixture).mockRejectedValueOnce(new Error("response lost"));
  expect((await send("launch")).status).toBe(202);
  await abortAllDurableObjects();
  const pending = await send("launch");
  expect(pending.status).toBe(202);
  const { assignment } = await pending.json<{ assignment: string }>();
  vi.mocked(verifyRunner).mockResolvedValue("94");
  expect((await send(assignment)).status).toBe(200);
  expect(await (await send("launch")).json()).toEqual({
    assignment,
    run: "94",
  });
  expect(dispatchFixture).toHaveBeenCalledTimes(1);
});

it("retries a failed preflight with the original reservation and assignment", async () => {
  vi.mocked(verifyRunner).mockResolvedValue("11");
  const dispatch = vi
    .mocked(dispatchFixture)
    .mockRejectedValueOnce(new DispatchPreflightError("installation"))
    .mockResolvedValueOnce("81");
  const rejected = await send("launch");
  expect(rejected.status).toBe(503);
  expect(await rejected.json()).toEqual({ preflight: "installation" });
  await abortAllDurableObjects();
  expect((await send("launch")).status).toBe(200);
  expect(dispatch.mock.calls[0]?.[1]).toBe(dispatch.mock.calls[1]?.[1]);
});

it("keeps an exhausted fixture blocked after eviction without another dispatch", async () => {
  vi.mocked(verifyRunner).mockResolvedValue("11");
  for (let sequence = 1; sequence <= 3; sequence++) {
    expect((await send("prepare")).status).toBe(200);
    await runInDurableObject(
      env.DELIVERIES.getByName("dispatch-fixture:" + sha),
      (_, ctx) => {
        ctx.storage.sql.exec(
          "UPDATE attempts SET expires=1 WHERE sequence=?",
          sequence,
        );
      },
    );
  }
  const exhausted = await send("launch");
  expect(exhausted.status).toBe(409);
  expect(await exhausted.json()).toEqual({ state: "blocked" });
  await abortAllDurableObjects();
  expect((await send("prepare")).status).toBe(409);
  expect((await send("launch")).status).toBe(409);
  expect(dispatchFixture).not.toHaveBeenCalled();
});
