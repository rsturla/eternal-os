import type { Bindings } from "../env";
import { inspectFixture } from "../github/run";

type Result = Awaited<ReturnType<typeof inspectFixture>>;
type Review = {
  assignment: string;
  run: string;
  sha: string;
  state: Result | "blocked";
  attempts: number;
};
const key = "fixture-review";
const delays = [5, 15, 30, 60, 120, 240, 300];

// Each deployment fixture has its own Durable Object. Never wait on a hosted runner.
export function review(storage: DurableObjectStorage) {
  return storage.get<Review>(key);
}

export async function scheduleReview(
  storage: DurableObjectStorage,
  assignment: string,
  run: string,
  sha: string,
) {
  await storage.transaction(async (txn) => {
    const previous = await txn.get<Review>(key);
    if (previous?.assignment === assignment) return;
    await txn.put<Review>(key, {
      assignment,
      run,
      sha,
      state: "pending",
      attempts: 0,
    });
    await txn.setAlarm(Date.now() + delays[0]! * 1000);
  });
}

export async function verifyReview(
  storage: DurableObjectStorage,
  env: Bindings,
  current: Review,
) {
  if (current.state !== "pending") return;
  // A crash while reading GitHub must leave another wakeup behind.
  await storage.setAlarm(Date.now() + 60000);
  let state: Review["state"] = "pending";
  if (env.DISPATCH_PROBE_SHA !== current.sha) state = "blocked";
  else {
    try {
      state = await inspectFixture(
        env,
        current.run,
        current.sha,
        current.assignment,
      );
    } catch {
      // An outage gives no evidence of success. Bound retries below.
    }
  }
  const attempts = current.attempts + 1;
  const delay = delays[attempts];
  if (state === "pending" && !delay) state = "blocked";
  await storage.transaction(async (txn) => {
    const latest = await txn.get<Review>(key);
    if (
      latest?.assignment !== current.assignment ||
      latest.attempts !== current.attempts
    )
      return;
    await txn.put(key, { ...current, state, attempts });
    if (state === "pending" && delay)
      await txn.setAlarm(Date.now() + delay * 1000);
    else await txn.deleteAlarm();
  });
}
