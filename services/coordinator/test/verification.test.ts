import { env } from "cloudflare:workers";
import {
  abortAllDurableObjects,
  reset,
  runInDurableObject,
  runDurableObjectAlarm,
} from "cloudflare:test";
import { afterEach, expect, it, vi } from "vitest";
import {
  review,
  scheduleReview,
  verifyReview,
} from "../src/transactions/verification";
import { inspectFixture } from "../src/github/run";

vi.mock("../src/github/run", () => ({ inspectFixture: vi.fn() }));
const sha = "a".repeat(40);
const config = { ...env, WEBHOOK_SECRET: "test", DISPATCH_PROBE_SHA: sha };
const stub = () => env.DELIVERIES.getByName("dispatch-fixture:" + sha);
const first = "b".repeat(64);
const second = "c".repeat(64);
const usingStorage = <T>(f: (s: DurableObjectStorage) => T) =>
  runInDurableObject(stub(), (_, ctx) => f(ctx.storage));
const begin = () => usingStorage((s) => scheduleReview(s, first, "123", sha));
const wake = () =>
  usingStorage(async (s) => {
    const pending = await review(s);
    if (!pending) throw new Error("missing review");
    await verifyReview(s, config, pending);
    return s.getAlarm();
  });
afterEach(async () => {
  await reset();
  vi.resetAllMocks();
});

it("persists an alarm across eviction and verifies the completed run once", async () => {
  vi.mocked(inspectFixture)
    .mockResolvedValueOnce("pending")
    .mockRejectedValueOnce(new Error("outage"))
    .mockResolvedValueOnce("verified");
  await begin();
  await abortAllDurableObjects();
  expect(await wake()).toBeGreaterThan(Date.now());
  expect(await wake()).toBeGreaterThan(Date.now());
  expect(await wake()).toBeNull();
  await begin();
  expect(await stub().fixtureReview()).toMatchObject({
    attempts: 3,
    state: "verified",
    run: "123",
  });
  expect(await wake()).toBeNull();
  expect(inspectFixture).toHaveBeenCalledTimes(3);
});

it("fences a late result after a new attempt and blocks after the retry budget", async () => {
  await begin();
  await usingStorage(async (s) => {
    const stale = await review(s);
    await scheduleReview(s, second, "456", sha);
    vi.mocked(inspectFixture)
      .mockResolvedValueOnce("verified")
      .mockResolvedValue("pending");
    await verifyReview(s, config, stale!);
    expect(await review(s)).toMatchObject({
      assignment: second,
      state: "pending",
      attempts: 0,
    });
  });
  for (let i = 0; i < 6; i++) expect(await wake()).toBeGreaterThan(Date.now());
  expect(await wake()).toBeNull();
  expect(await stub().fixtureReview()).toMatchObject({
    attempts: 7,
    state: "blocked",
  });
});

it("blocks a superseded deployment without calling GitHub", async () => {
  await begin();
  await runDurableObjectAlarm(stub());
  expect(await stub().fixtureReview()).toMatchObject({ state: "blocked" });
  expect(inspectFixture).not.toHaveBeenCalled();
});
