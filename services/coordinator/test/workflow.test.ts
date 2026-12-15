import { env } from "cloudflare:workers";
import { introspectWorkflowInstance, reset } from "cloudflare:test";
import { afterEach, expect, it, vi } from "vitest";
import { dispatchProbe } from "../src/dispatch-probe";
import { instanceId } from "../src/transactions/workflow";
import { verifyRunner } from "../src/github/oidc";

vi.mock(import("../src/github/oidc"), async (original) => ({
  ...(await original()),
  verifyRunner: vi.fn(),
}));

const sha = "f".repeat(40);
const id = instanceId(sha);

function request(action: "supervise" | "workflow") {
  return dispatchProbe(
    new Request("https://worker.test/staging/dispatch", {
      method: "POST",
      headers: { authorization: "Bearer fixture", "x-assignment": action },
    }),
    { ...env, WEBHOOK_SECRET: "test", DISPATCH_PROBE_SHA: sha },
  );
}
afterEach(async () => {
  vi.resetAllMocks();
  await reset();
});

it("resumes the same Workflow and requires an independently verified run", async () => {
  vi.mocked(verifyRunner).mockResolvedValue("777");
  await using instance = await introspectWorkflowInstance(
    env.STAGING_TRANSACTIONS,
    id,
  );
  const pending = {
    sha,
    assignment: "b".repeat(64),
    state: "pending",
    run: "42",
    attempts: 0,
  };
  const verified = { ...pending, state: "verified", attempts: 1 };
  await instance.modify(async (m) => {
    await m.disableSleeps();
    await m.mockStepResult({ name: "Start or recover dispatch" }, true);
    await m.mockStepResult({ name: "Read verification 0" }, pending);
    await m.mockStepResult({ name: "Read verification 1" }, verified);
  });
  expect((await request("supervise")).status).toBe(200);
  await instance.waitForStatus("complete");
  expect(await instance.getOutput()).toEqual(verified);
  for (const action of ["supervise", "workflow"] as const) {
    expect(await (await request(action)).json()).toEqual({
      id,
      status: "complete",
      output: verified,
    });
  }
});

it("cannot dispatch for a superseded deployment", async () => {
  const other = "e".repeat(40);
  const previous = instanceId(other);
  await using instance = await introspectWorkflowInstance(
    env.STAGING_TRANSACTIONS,
    previous,
  );
  await env.STAGING_TRANSACTIONS.create({
    id: previous,
    params: { sha: other },
  });
  await instance.waitForStatus("complete");
  expect(await instance.getOutput()).toEqual({ state: "blocked", sha: other });
});
