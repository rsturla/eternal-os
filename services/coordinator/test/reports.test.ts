import { env } from "cloudflare:workers";
import {
  abortAllDurableObjects,
  reset,
  runInDurableObject,
} from "cloudflare:test";
import { afterEach, expect, it, vi } from "vitest";
import { Deliveries } from "../src/deliveries";
import { checkRevision } from "../src/github/pull-request";
import { reportObservation } from "../src/github/checks";

vi.mock("../src/github/pull-request", () => ({ checkRevision: vi.fn() }));
vi.mock("../src/github/checks", () => ({ reportObservation: vi.fn() }));
const read = vi.mocked(checkRevision);
const report = vi.mocked(reportObservation);
const base = "a".repeat(40);
const initial = {
  delivery: "first",
  body: "one",
  head: "b".repeat(40),
  number: 146,
  base,
};
const next = {
  ...initial,
  delivery: "second",
  body: "two",
  head: "c".repeat(40),
};
const bindings = { ...env, WEBHOOK_SECRET: "local", SHADOW_CHECKS: true };
const stub = () => env.DELIVERIES.getByName(env.REPOSITORY_ID);
const withLedger = <T>(
  fn: (ledger: Deliveries, storage: DurableObjectStorage) => T,
) =>
  runInDurableObject(stub(), (_, ctx) =>
    fn(new Deliveries(ctx, bindings), ctx.storage),
  );
const states = () =>
  withLedger((_, s) =>
    s.sql
      .exec(
        "SELECT delivery,status,attempts,check_id FROM reports ORDER BY rowid",
      )
      .toArray(),
  );
const wake = () =>
  withLedger(async (ledger, s) => {
    s.sql.exec("UPDATE reports SET due=0 WHERE status='pending'");
    await ledger.alarm();
    return s.getAlarm();
  });
afterEach(async () => {
  vi.resetAllMocks();
  await reset();
});

it("recovers pending reports after eviction and supersedes older deliveries", async () => {
  read.mockImplementation(async (_, event) => ({
    ...initial,
    ...event,
    tip: base,
  }));
  report.mockResolvedValue(71);
  await withLedger(async (ledger) => {
    expect(await ledger.observe(initial)).toBe("observed");
    expect(await ledger.observe(next)).toBe("observed");
    expect(await ledger.observe(next)).toBe("duplicate");
  });
  await abortAllDurableObjects();
  expect(await wake()).toBeNull();
  expect(await wake()).toBeNull();
  expect(report).toHaveBeenCalledTimes(1);
  expect(report.mock.calls[0]?.[1].head).toBe(next.head);
  expect(await states()).toEqual([
    { delivery: "first", status: "superseded", attempts: 0, check_id: null },
    { delivery: "second", status: "reported", attempts: 1, check_id: 71 },
  ]);
});

it("does not let a late read replace the current head", async () => {
  let resolve!: (value: typeof initial & { tip: string }) => void;
  const promise = new Promise<typeof initial & { tip: string }>((done) => {
    resolve = done;
  });
  read
    .mockReturnValueOnce(promise)
    .mockResolvedValueOnce({ ...next, tip: base })
    .mockResolvedValueOnce("stale");
  await withLedger(async (ledger) => {
    const old = ledger.observe(initial);
    expect(await ledger.observe(next)).toBe("observed");
    resolve({ ...initial, tip: base });
    expect(await old).toBe("stale");
  });
  expect(await states()).toMatchObject([
    { delivery: "second", status: "pending" },
  ]);
});

it("rechecks eligibility and stops reporting closed heads", async () => {
  read
    .mockResolvedValueOnce({ ...initial, tip: base })
    .mockResolvedValueOnce("stale");
  await withLedger((ledger) => ledger.observe(initial));
  expect(await wake()).toBeNull();
  expect(report).not.toHaveBeenCalled();
  expect(await states()).toMatchObject([{ status: "stale" }]);
});

it("bounds recovery attempts through outages", async () => {
  read
    .mockResolvedValueOnce({ ...initial, tip: base })
    .mockResolvedValue("rate-limited");
  await withLedger((ledger) => ledger.observe(initial));
  for (const seconds of [30, 120, 600, 1800]) {
    const start = Date.now();
    expect(await wake()).toBeGreaterThanOrEqual(start + 1000 * seconds);
  }
  expect(await wake()).toBeNull();
  expect(await states()).toMatchObject([{ status: "blocked", attempts: 5 }]);
  expect(report).not.toHaveBeenCalled();
});

it("does not enqueue writes in the default read-only deployment", async () => {
  read.mockImplementation(async (_, event) => ({
    ...initial,
    ...event,
    tip: base,
  }));
  await runInDurableObject(stub(), async (ledger, ctx) => {
    expect(await ledger.observe(initial)).toBe("observed");
    expect(await ctx.storage.getAlarm()).toBeNull();
  });
  expect(await states()).toEqual([]);
});

it("does not acknowledge an older delivery if a new head arrives during the write", async () => {
  read.mockImplementation(async (_, event) => ({
    ...initial,
    ...event,
    tip: base,
  }));
  await withLedger(async (ledger) => {
    await ledger.observe(initial);
    report.mockImplementationOnce(async (_env, _row, _tip, isCurrent) => {
      expect(isCurrent()).toBe(true);
      await ledger.observe(next);
      expect(isCurrent()).toBe(false);
      return 71;
    });
    await ledger.alarm();
  });
  expect(await states()).toMatchObject([
    { status: "superseded", check_id: null },
    { status: "pending", check_id: null },
  ]);
});
