import { review, watchLaunch } from "./verification";
// Hosted smoke test only. The caller cannot provide a plan, checkpoint or evidence.
import fixture from "../../../../tests/fixtures/wave.json";
import { sha256Hex } from "../sha256";
import { AssignmentConflict, boundRun, RetryExhausted } from "./attempts";
import type { Bindings } from "../env";
import { dispatchFixture, DispatchPreflightError } from "../github/dispatch";
import { Journal } from "./journal";

const { revision, checkpoint, wave } = fixture;
const encode = (text: string) => new TextEncoder().encode(text);

export async function prepareFixture(storage: DurableObjectStorage) {
  storage.sql.exec(
    "CREATE TABLE IF NOT EXISTS launches(assignment TEXT PRIMARY KEY)",
  );
  const journal = new Journal(storage);
  const text = JSON.stringify(fixture);
  const plan = await sha256Hex(encode(text));
  const reservation = await sha256Hex(encode("fixture-reservations:" + plan));
  const current = journal.start({ revision, checkpoint, wave });
  if (current.phase === "planning")
    await journal.plan(revision, current.version, text, plan);
  if (current.phase === "blocked") return null;
  try {
    return await journal.dispatch(
      revision,
      2,
      Math.floor(Date.now() / 1000) + 900,
      reservation,
    );
  } catch (error) {
    if (error instanceof RetryExhausted) return null;
    throw error;
  }
}

export function claimFixture(
  storage: DurableObjectStorage,
  assignment: string,
  run: string,
) {
  const journal = new Journal(storage);
  try {
    journal.claim(revision, 2, assignment, run);
    return true;
  } catch (error) {
    if (error instanceof AssignmentConflict) return false;
    throw error;
  }
}

// Insert before sending. If the POST succeeds but its response is lost, only
// the authenticated runner can fill the missing run ID until this lease expires.
export async function launchFixture(
  storage: DurableObjectStorage,
  env: Bindings,
) {
  const sql = storage.sql;
  const prior = await review(storage);
  // Re-delivery after lease expiry must still return the confirmed launch.
  if (prior) {
    const confirmed = prior.run ?? boundRun(sql, prior.assignment);
    if (confirmed) return { assignment: prior.assignment, run: confirmed };
    if (prior.state !== "pending") return null;
  }
  const attempt = await prepareFixture(storage);
  if (!attempt) return null;
  const { assignment, run } = attempt;
  if (run) return { assignment, run };
  if (env.DISPATCH_PROBE_SHA)
    await watchLaunch(
      storage,
      assignment,
      attempt.expires,
      env.DISPATCH_PROBE_SHA,
    );
  const inserted = sql
    .exec(
      "INSERT INTO launches(assignment) VALUES(?) ON CONFLICT DO NOTHING RETURNING assignment",
      assignment,
    )
    .toArray();
  if (!inserted.length) return { assignment, run: null };
  let dispatched: string;
  try {
    dispatched = await dispatchFixture(env, assignment);
  } catch (error) {
    if (error instanceof DispatchPreflightError) {
      sql.exec("DELETE FROM launches WHERE assignment=?", assignment);
      return { assignment, run: null, preflight: error.stage };
    }
    // The runner may still arrive. Do not expose upstream errors or mint a second run.
    console.warn("Unconfirmed staging dispatch", assignment);
    return { assignment, run: null };
  }
  if (!claimFixture(storage, assignment, dispatched))
    throw new AssignmentConflict("Unexpected dispatched run");
  return { assignment, run: dispatched };
}

export function wasLaunched(sql: SqlStorage, assignment: string) {
  return (
    sql.exec("SELECT 1 FROM launches WHERE assignment=?", assignment).toArray()
      .length === 1
  );
}
