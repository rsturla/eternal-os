import { boundRun } from "./attempts";
import type { Bindings } from "../env";
import { inspectFixture } from "../github/run";

type Result = Awaited<ReturnType<typeof inspectFixture>>;
type Review = {
  assignment: string;
  run: string | null;
  sha: string;
  state: Result | "blocked";
  attempts: number;
  expires?: number;
};
const key = "fixture-review";
const delays = [5, 15, 30, 60, 120, 240, 300];

// Each deployment fixture has its own Durable Object. Never wait on a hosted runner.
export function review(storage: DurableObjectStorage) {
  return storage.get<Review>(key);
}

// Persist a wakeup before the dispatch POST. A lost reply cannot leave an
// unclaimed attempt pending indefinitely. Never reset an already bound run.
export async function watchLaunch(
  storage: DurableObjectStorage,
  assignment: string,
  expires: number,
  sha: string,
) {
  await storage.transaction(async (txn) => {
    const previous = await txn.get<Review>(key);
    if (previous?.assignment === assignment) return;
    await txn.put<Review>(key, {
      assignment,
      run: null,
      sha,
      expires,
      state: "pending",
      attempts: 0,
    });
    await txn.setAlarm(expires * 1000);
  });
}

export async function scheduleReview(
  storage: DurableObjectStorage,
  assignment: string,
  run: string,
  sha: string,
) {
  await storage.transaction(async (txn) => {
    const previous = await txn.get<Review>(key);
    if (previous?.assignment === assignment && previous.run) return;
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

function unchanged(latest: Review | undefined, current: Review) {
  return (
    latest?.assignment === current.assignment &&
    latest.run === current.run &&
    latest.attempts === current.attempts &&
    latest.state === "pending" &&
    latest.expires === current.expires &&
    latest.sha === current.sha
  );
}

async function rearm(
  storage: DurableObjectStorage,
  current: Review,
  time: number,
) {
  return storage.transaction(async (txn) => {
    if (!unchanged(await txn.get<Review>(key), current)) return false;
    await txn.setAlarm(time);
    return true;
  });
}

export async function verifyReview(
  storage: DurableObjectStorage,
  env: Bindings,
  current: Review,
  retry?: () => Promise<{ assignment: string } | null>,
) {
  if (current.state !== "pending") return;
  // A crash while reading GitHub must leave another wakeup behind.
  if (!(await rearm(storage, current, Date.now() + 60000))) return;
  let state: Review["state"] = "pending";
  if (env.DISPATCH_PROBE_SHA !== current.sha) state = "blocked";
  else if (current.run === null) {
    // A crash after binding the GitHub run can precede scheduleReview.
    const run = boundRun(storage.sql, current.assignment);
    if (run)
      return scheduleReview(storage, current.assignment, run, current.sha);
    if (current.expires && current.expires * 1000 > Date.now()) {
      await rearm(storage, current, current.expires * 1000);
      return;
    }
    // A retry mints a fenced assignment or returns null on exhaustion.
    if (retry && (await retry())) return;
    state = "blocked";
  } else {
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
    if (!unchanged(latest, current)) return;
    await txn.put(key, { ...current, state, attempts });
    if (state === "pending" && delay)
      await txn.setAlarm(Date.now() + delay * 1000);
    else await txn.deleteAlarm();
  });
}
