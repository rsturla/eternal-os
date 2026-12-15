import { z } from "zod";
import type { Target } from "./targets";

const cost = z.strictObject({
  seconds: z.int().positive(),
  bytes: z.int().positive(),
});
const limits = cost.extend({
  maxPackages: z.int().positive(),
  slots: z.int().nonnegative(),
});
type Cost = z.infer<typeof cost>;
type Work = { name: string; source: string | null };
type Batch = Cost & { items: Work[] };

// Call once per runner pool with the capacity left after reservations,
// throttling, setup and upload margins. Never mix snapshots or architectures.
export function batches(
  inventory: readonly Target[],
  platform: Target["platform"],
  observations: ReadonlyMap<string, Cost>,
  capacity: z.infer<typeof limits>,
) {
  const budget = limits.parse(capacity);
  const sources = new Map(
    inventory
      .filter((t) => t.platform === "source")
      .map((t) => [t.name, t.receipt]),
  );
  const jobs: Batch[] = [];
  const oversized: Work[] = [];
  const deferred: Work[] = [];
  for (const target of inventory) {
    if (target.platform !== platform || target.receipt) continue;
    const source = sources.get(target.name);
    if (source === undefined) throw new Error("Missing source target");
    if (platform !== "source" && !source) continue;
    const item = { name: target.name, source };
    // No measurements yet. Give this package a dedicated job.
    const estimate = cost.parse(
      observations.get(target.name) ?? {
        seconds: budget.seconds,
        bytes: budget.bytes,
      },
    );
    if (estimate.seconds > budget.seconds || estimate.bytes > budget.bytes) {
      oversized.push(item);
      continue;
    }
    let job = jobs.find(
      (candidate) =>
        candidate.items.length < budget.maxPackages &&
        candidate.seconds <= budget.seconds - estimate.seconds &&
        candidate.bytes <= budget.bytes - estimate.bytes,
    );
    if (!job) {
      if (jobs.length >= budget.slots) {
        deferred.push(item);
        continue;
      }
      job = { seconds: 0, bytes: 0, items: [] };
      jobs.push(job);
    }
    job.items.push(item);
    job.seconds += estimate.seconds;
    job.bytes += estimate.bytes;
  }
  return { jobs, oversized, deferred };
}
