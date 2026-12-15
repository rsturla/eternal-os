import { expect, it } from "vitest";
import { batches } from "../src/transactions/batches";
import type { Target } from "../src/transactions/targets";

const capacity = { seconds: 100, bytes: 1000, maxPackages: 3, slots: 2 };
const source = "a".repeat(64);
function inventory(names: string[]) {
  return names.flatMap((name) =>
    (["source", "x86_64", "aarch64"] as const).map((platform) => ({
      name,
      platform,
      receipt: platform === "source" ? source : null,
      assignment: platform === "source" ? "b".repeat(64) : null,
    })),
  );
}
it("packs only measured work within the disk, timeout and slot budgets", () => {
  const history = new Map([
    ["a", { seconds: 10, bytes: 900 }],
    ["b", { seconds: 90, bytes: 150 }],
    ["c", { seconds: 15, bytes: 80 }],
    ["d", { seconds: 95, bytes: 10 }],
    ["e", { seconds: 101, bytes: 1 }],
    ["f", { seconds: 1, bytes: 1001 }],
  ]);
  const targets = inventory([...history.keys(), "unknown"]);
  const plan = batches(targets, "x86_64", history, capacity);
  expect(plan.jobs.map((job) => job.items.map((item) => item.name))).toEqual([
    ["a", "c"],
    ["b"],
  ]);
  expect(plan.oversized.map((t) => t.name)).toEqual(["e", "f"]);
  expect(plan.deferred.map((t) => t.name)).toEqual(["d", "unknown"]);
  expect(
    batches(targets, "x86_64", history, { ...capacity, slots: 0 }).jobs,
  ).toEqual([]);
  expect(
    batches(targets, "x86_64", history, { ...capacity, maxPackages: 1 }).jobs[0]
      ?.items,
  ).toHaveLength(1);
  expect(() =>
    batches(targets, "x86_64", history, { ...capacity, slots: -1 }),
  ).toThrow();
});
it("waits for verified sources and omits completed siblings", () => {
  const targets: Target[] = inventory(["a", "b", "c"]);
  for (const t of targets) {
    if (t.name === "a") t.receipt = t.assignment = null;
    if (t.name === "b" && t.platform === "aarch64") {
      t.receipt = "c".repeat(64);
      t.assignment = "d".repeat(64);
    }
  }
  const schedule = (platform: Target["platform"]) =>
    batches(targets, platform, new Map(), capacity).jobs.map(
      (job) => job.items,
    );
  expect(schedule("source")).toEqual([[{ name: "a", source: null }]]);
  expect(schedule("aarch64")).toEqual([[{ name: "c", source }]]);
  expect(schedule("x86_64")).toEqual([
    [{ name: "b", source }],
    [{ name: "c", source }],
  ]);
});
