import { env } from "cloudflare:workers";
import { reset } from "cloudflare:test";
import { afterEach, expect, it, vi } from "vitest";
import { reconcile } from "../src/reconcile";
import { verifyRunner } from "../src/github/oidc";
import { checkRevision } from "../src/github/pull-request";

vi.mock(import("../src/github/oidc"), async (original) => ({
  ...(await original()),
  verifyRunner: vi.fn(),
}));
vi.mock("../src/github/pull-request", () => ({ checkRevision: vi.fn() }));

const sha = "a".repeat(40);
const config = {
  ...env,
  WEBHOOK_SECRET: "local",
  SHADOW_CHECKS: true,
  RECONCILE: sha + ":118",
};
const request = new Request("https://worker.test/staging/reconcile?pr=42", {
  method: "POST",
  headers: { Authorization: "Bearer example" },
});
afterEach(async () => {
  vi.resetAllMocks();
  await reset();
});

it("pins reconciliation to one PR and one deployment, including on redelivery", async () => {
  vi.mocked(verifyRunner).mockResolvedValue("123");
  vi.mocked(checkRevision).mockResolvedValue({
    number: 118,
    head: "b".repeat(40),
    base: sha,
    tip: "c".repeat(40),
  });
  expect(await (await reconcile(request, config)).json()).toEqual({
    result: "replan",
  });
  expect(verifyRunner).toHaveBeenCalledWith(
    "example",
    config,
    sha,
    "reconcile:118",
  );
  expect(await (await reconcile(request, config)).json()).toEqual({
    result: "duplicate",
  });
  expect(checkRevision).toHaveBeenCalledTimes(1);
  expect(vi.mocked(checkRevision).mock.calls[0]?.[1]).toMatchObject({
    number: 118,
    delivery: "reconcile:123:118",
  });
});
it("never observes an unauthorized, disabled or stale target", async () => {
  for (const RECONCILE of ["", sha + ":", "invalid:118", sha + ":0"]) {
    expect((await reconcile(request, { ...config, RECONCILE })).status).toBe(
      404,
    );
  }
  expect(
    (await reconcile(request, { ...config, SHADOW_CHECKS: false })).status,
  ).toBe(404);
  expect(verifyRunner).not.toHaveBeenCalled();
  vi.mocked(verifyRunner).mockRejectedValueOnce(new Error("wrong workflow"));
  expect((await reconcile(request, config)).status).toBe(403);
  expect(checkRevision).not.toHaveBeenCalled();
  vi.mocked(verifyRunner).mockResolvedValue("123");
  vi.mocked(checkRevision).mockResolvedValue("stale");
  expect(await (await reconcile(request, config)).json()).toEqual({
    result: "stale",
  });
});
