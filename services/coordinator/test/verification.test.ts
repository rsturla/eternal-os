import { dispatchFixture } from "../src/github/dispatch";
import {
  prepareFixture,
  claimFixture,
  launchFixture,
} from "../src/transactions/fixture";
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
  watchLaunch,
} from "../src/transactions/verification";
import { inspectFixture } from "../src/github/run";

vi.mock("../src/github/dispatch", async (original) => ({
  ...(await original<typeof import("../src/github/dispatch")>()),
  dispatchFixture: vi.fn(),
}));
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
    vi.mocked(inspectFixture).mockResolvedValue("pending");
    const alarm = await s.getAlarm();
    await verifyReview(s, config, stale!);
    expect(inspectFixture).not.toHaveBeenCalled();
    expect(await s.getAlarm()).toBe(alarm);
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

it("recovers a bound run if the object dies before review scheduling", async () => {
  const assignment = await usingStorage(async (storage) => {
    const attempt = await prepareFixture(storage.sql);
    await watchLaunch(storage, attempt!.assignment, attempt!.expires, sha);
    expect(claimFixture(storage.sql, attempt!.assignment, "123")).toBe(true);
    return attempt!.assignment;
  });
  await abortAllDurableObjects();
  await wake();
  expect(await stub().fixtureReview()).toMatchObject({
    assignment,
    run: "123",
    state: "pending",
  });
  vi.mocked(inspectFixture).mockResolvedValueOnce("verified");
  await wake();
  expect(await stub().fixtureReview()).toMatchObject({ state: "verified" });
});

it("waits for an unknown dispatch to expire and reconciles exhaustion", async () => {
  const retry = vi.fn().mockResolvedValue(null);
  await usingStorage(async (storage) => {
    const attempt = await prepareFixture(storage.sql);
    await watchLaunch(storage, attempt!.assignment, attempt!.expires, sha);
    const pending = (await review(storage))!;
    await verifyReview(storage, config, pending, retry);
    expect(retry).not.toHaveBeenCalled();
    expect(await storage.getAlarm()).toBe(attempt!.expires * 1000);
    const now = vi.spyOn(Date, "now").mockReturnValue(attempt!.expires * 1000);
    try {
      await verifyReview(storage, config, pending, retry);
    } finally {
      now.mockRestore();
    }
    expect(retry).toHaveBeenCalledTimes(1);
    expect(await review(storage)).toMatchObject({ state: "blocked" });
    expect(await storage.getAlarm()).toBeNull();
  });
});

it("ignores a completed GitHub read when another assignment takes over in flight", async () => {
  await begin();
  await usingStorage(async (storage) => {
    const previous = (await review(storage))!;
    vi.mocked(inspectFixture).mockImplementationOnce(async () => {
      await scheduleReview(storage, second, "456", sha);
      return "verified";
    });
    await verifyReview(storage, config, previous);
    expect(await review(storage)).toMatchObject({
      assignment: second,
      run: "456",
      state: "pending",
      attempts: 0,
    });
    expect(await storage.getAlarm()).toBeGreaterThan(Date.now());
  });
});

it("retries an ambiguous launch only after expiry and keeps the confirmed run", async () => {
  const dispatch = vi
    .mocked(dispatchFixture)
    .mockRejectedValueOnce(new Error("lost response"))
    .mockResolvedValueOnce("321");
  await usingStorage(async (storage) => {
    const initial = await launchFixture(storage, config);
    expect(initial?.run).toBeNull();
    const pending = (await review(storage))!;
    expect(pending.assignment).toBe(initial!.assignment);
    expect(await storage.getAlarm()).toBe(pending.expires! * 1000);
    const launch = async () => {
      const result = await launchFixture(storage, config);
      if (result?.run)
        await scheduleReview(storage, result.assignment, result.run, sha);
      return result;
    };
    await verifyReview(storage, config, pending, launch);
    expect(dispatch).toHaveBeenCalledTimes(1);
    const clock = vi
      .spyOn(Date, "now")
      .mockReturnValue(pending.expires! * 1000);
    try {
      await verifyReview(storage, config, pending, launch);
      const next = (await review(storage))!;
      expect(next.assignment).not.toBe(pending.assignment);
      expect(next.run).toBe("321");
      expect(claimFixture(storage.sql, pending.assignment, "123")).toBe(false);
      clock.mockReturnValue((pending.expires! + 1800) * 1000);
      expect((await launch())?.run).toBe("321");
      expect(dispatch).toHaveBeenCalledTimes(2);
    } finally {
      clock.mockRestore();
    }
  });
});
