import { sha256Hex } from "../sha256";
import { Attempts, AssignmentConflict, RetryExhausted } from "./attempts";
import { Targets, type TargetResult } from "./targets";
import { z } from "zod";
import { readWave, type Wave } from "../wave";

const digest = z.string().regex(/^[0-9a-f]{64}$/);
const phase = z.enum([
  "planning",
  "building",
  "sealing",
  "accepting",
  "ready",
  "blocked",
  "cancelled",
  "superseded",
]);
const entry = z.strictObject({
  revision: digest,
  version: z.int().positive(),
  checkpoint: digest,
  wave: z.int().nonnegative(),
  phase,
  reference: digest.nullable(),
});
export type Entry = z.infer<typeof entry>;
type Phase = Entry["phase"];

const stages = {
  build: "building",
  seal: "sealing",
  accept: "accepting",
  empty: "ready",
} as const;
const stopReason = z.enum(["blocked", "cancelled", "superseded"]);
const active = new Set<Phase>(["planning", "building", "sealing", "accepting"]);

// A trusted caller supplies immutable object references after verification.
// The last committed row is the cursor. There is no second mutable copy to repair.
export class Journal {
  private targets: Targets;
  private sql: SqlStorage;
  private attempts: Attempts;
  constructor(
    private storage: DurableObjectStorage,
    now: () => number = () => Math.floor(Date.now() / 1000),
  ) {
    const { sql } = storage;
    this.sql = sql;
    this.targets = new Targets(sql);
    this.attempts = new Attempts(sql, now);
    sql.exec(`CREATE TABLE IF NOT EXISTS transitions (
      revision TEXT NOT NULL, version INTEGER NOT NULL, checkpoint TEXT NOT NULL,
      wave INTEGER NOT NULL, phase TEXT NOT NULL, reference TEXT,
      PRIMARY KEY(revision, version)) WITHOUT ROWID`);
  }

  latest(revision: string): Entry | undefined {
    const [row] = this.sql
      .exec(
        "SELECT * FROM transitions WHERE revision=? ORDER BY version DESC LIMIT 1",
        digest.parse(revision),
      )
      .toArray();
    return row && entry.parse(row);
  }

  private append(value: Entry): Entry {
    const next = entry.parse(value);
    this.sql.exec(
      "INSERT INTO transitions(revision,version,checkpoint,wave,phase,reference) VALUES(?,?,?,?,?,?)",
      next.revision,
      next.version,
      next.checkpoint,
      next.wave,
      next.phase,
      next.reference,
    );
    return next;
  }

  start(cursor: Pick<Wave, "revision" | "checkpoint" | "wave">): Entry {
    const first = entry.parse({
      ...cursor,
      phase: "planning",
      version: 1,
      reference: null,
    });
    const current = this.latest(first.revision);
    if (!current) return this.append(first);
    const original = this.at(first.revision, 1);
    if (
      original.checkpoint !== first.checkpoint ||
      original.wave !== first.wave
    )
      throw new Error("Revision already bound to another checkpoint");
    return current;
  }

  private at(revision: string, version: number): Entry {
    return entry.parse(
      this.sql
        .exec(
          "SELECT * FROM transitions WHERE revision=? AND version=?",
          revision,
          version,
        )
        .one(),
    );
  }

  // The ready reference is either a verified acceptance manifest or the
  // planner's empty decision. Only the former creates a package generation.
  generation(revision: string, evidence: string, baseline: string): string {
    const ready = this.latest(revision);
    if (ready?.phase !== "ready" || ready.reference !== evidence)
      throw new Error("Missing verified evidence");
    const previous = this.at(revision, ready.version - 1);
    if (previous.phase === "planning") return baseline;
    if (previous.phase !== "accepting" || evidence === baseline)
      throw new Error("Invalid generation transition");
    return evidence;
  }

  private current(revision: string, version: number): Entry {
    const row = this.latest(revision);
    if (!row || row.version !== version || !active.has(row.phase))
      throw new AssignmentConflict("Stale or terminal transaction");
    return row;
  }

  // Persist the verified planner blob's digest before dispatching its work.
  async plan(
    revision: string,
    version: number,
    text: string,
    expected: string,
  ): Promise<Entry> {
    const reference = await sha256Hex(new TextEncoder().encode(text));
    if (reference !== expected) throw new Error("Planner digest mismatch");
    // Hashing can yield. Read the cursor after the last await.
    const current = this.current(revision, version);
    if (current.phase !== "planning")
      throw new Error("No planner decision expected");
    const plan = readWave(JSON.parse(text), current);
    const { decision } = plan;
    if (version > 1) {
      const previous = this.at(revision, version - 1);
      if (
        previous.phase === "sealing"
          ? decision.action !== "accept"
          : !["build", "seal"].includes(decision.action)
      )
        throw new Error("Invalid planner sequence");
    }
    return this.storage.transactionSync(() => {
      const next = this.append({
        ...current,
        version: version + 1,
        phase: stages[decision.action],
        reference,
      });
      this.targets.initialize(next, plan);
      return next;
    });
  }

  async dispatch(
    revision: string,
    version: number,
    expires: number,
    reservation: string | null,
  ) {
    const current = this.current(revision, version);
    if (current.phase === "planning")
      throw new Error("Missing planner decision");
    const prepared = await this.attempts.prepare(current, expires);
    const cursor = this.current(revision, version);
    try {
      return this.attempts.issue(cursor, prepared, reservation);
    } catch (error) {
      if (error instanceof RetryExhausted)
        this.stop(revision, version, "blocked", error.assignment);
      throw error;
    }
  }

  claim(revision: string, version: number, assignment: string, run: string) {
    this.attempts.bind(
      this.current(revision, version),
      assignment,
      run,
      "claim",
    );
  }

  inventory(revision: string, version: number) {
    return this.targets.inventory(this.current(revision, version));
  }

  // Called only by the independent verifier, never by the build job itself.
  recordTarget(
    revision: string,
    version: number,
    proof: { assignment: string; run: string },
    result: TargetResult,
  ) {
    const current = this.current(revision, version);
    if (current.phase !== "building")
      throw new AssignmentConflict("Not a build");
    this.attempts.bind(current, proof.assignment, proof.run, "verify");
    this.targets.record(current, proof.assignment, result);
  }

  // Only the Python advance step increments the wave. Sealing pins repositories
  // in the same wave. Acceptance records evidence against that sealed checkpoint.
  verified(
    revision: string,
    version: number,
    checkpoint: string,
    evidence: string,
    proof: { assignment: string; run: string },
  ): Entry {
    // A crash can lose the reply after the transition commits. Return only the
    // immediate successor for an identical proof. Never replay across supersession.
    const latest = this.latest(revision);
    if (
      latest &&
      latest.version === version + 1 &&
      version > 0 &&
      (latest.phase === "planning" || latest.phase === "ready") &&
      latest.checkpoint === checkpoint &&
      latest.reference === evidence &&
      this.attempts.matches(this.at(revision, version), proof)
    )
      return latest;
    const current = this.current(revision, version);
    if (current.phase === "planning")
      throw new Error("Missing planner decision");
    this.attempts.bind(current, proof.assignment, proof.run, "verify");
    const accepting = current.phase === "accepting";
    if ((current.checkpoint === checkpoint) !== accepting)
      throw new Error("Unexpected checkpoint change");
    if (
      current.phase === "building" &&
      this.targets.inventory(current).some((item) => !item.receipt)
    )
      throw new AssignmentConflict("Incomplete build targets");
    return this.append({
      revision,
      version: version + 1,
      checkpoint,
      wave: current.wave + (current.phase === "building" ? 1 : 0),
      phase: accepting ? "ready" : "planning",
      reference: digest.parse(evidence),
    });
  }

  stop(
    revision: string,
    version: number,
    reason: z.infer<typeof stopReason>,
    details: string,
  ): Entry {
    const current = this.current(revision, version);
    return this.append({
      ...current,
      version: version + 1,
      phase: stopReason.parse(reason),
      reference: digest.parse(details),
    });
  }
}
