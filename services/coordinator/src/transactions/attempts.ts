import { z } from "zod";
import { canonical, digest, type Identity } from "../identity";
import type { Entry } from "./journal";

export class AssignmentConflict extends Error {}

export class RetryExhausted extends AssignmentConflict {
  constructor(readonly assignment: string) {
    super("Retry budget exhausted");
  }
}

const hex = z.string().regex(/^[0-9a-f]{64}$/);
const runId = z.string().regex(/^[1-9][0-9]{0,19}$/);
const attempt = z.strictObject({
  assignment: hex,
  wire: z.string(),
  reservation: hex.nullable(),
  run: runId.nullable(),
  expires: z.int().positive(),
  sequence: z.int().positive(),
});
export type Attempt = z.infer<typeof attempt>;

// Recovery may need the binding after the lease expires. Never use this
// lookup to authorize new work or to validate a result.
export function boundRun(sql: SqlStorage, assignment: string) {
  return sql
    .exec<{ run: string | null }>(
      "SELECT run FROM attempts WHERE assignment=?",
      hex.parse(assignment),
    )
    .one().run;
}

// The dispatch unit is a frozen wave. Its build reservation manifest covers
// all sources and architectures. Retries may change only the attempt and lease.
export class Attempts {
  constructor(
    private sql: SqlStorage,
    private now: () => number,
  ) {
    sql.exec(`CREATE TABLE IF NOT EXISTS attempts (
      revision TEXT NOT NULL, version INTEGER NOT NULL, sequence INTEGER NOT NULL,
      assignment TEXT UNIQUE NOT NULL, wire TEXT NOT NULL, reservation TEXT,
      run TEXT UNIQUE, expires INTEGER NOT NULL,
      PRIMARY KEY(revision, version, sequence)) WITHOUT ROWID`);
  }

  private latest(cursor: Entry): Attempt | undefined {
    const [row] = this.sql
      .exec(
        `SELECT assignment,wire,reservation,run,expires,sequence FROM attempts
      WHERE revision=? AND version=? ORDER BY sequence DESC LIMIT 1`,
        cursor.revision,
        cursor.version,
      )
      .toArray();
    return row && attempt.parse(row);
  }

  // The caller must reread the cursor after preparing a new digest.
  async prepare(cursor: Entry, expires: number) {
    if (!Number.isSafeInteger(expires) || expires <= this.now())
      throw new Error("Invalid lease");
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const identity: Identity = {
      schema: "assignment/v1",
      revision: cursor.revision,
      work: hex.parse(cursor.reference),
      attempt: Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join(
        "",
      ),
      expires: String(expires),
    };
    return {
      wire: canonical(identity),
      assignment: await digest(identity),
      expires,
    };
  }

  issue(
    cursor: Entry,
    prepared: Awaited<ReturnType<Attempts["prepare"]>>,
    reservation: string | null,
  ): Attempt {
    if (cursor.phase === "building") hex.parse(reservation);
    else if (reservation !== null) throw new Error("Unexpected reservation");
    const previous = this.latest(cursor);
    const now = this.now();
    if (previous) {
      if (previous.reservation !== reservation)
        throw new Error("Changed release reservation");
      if (previous.expires > now) return previous;
    }
    const sequence = (previous?.sequence ?? 0) + 1;
    if (previous && sequence > 3) throw new RetryExhausted(previous.assignment);
    if (prepared.expires <= now)
      throw new Error("Lease expired before dispatch");
    const row = attempt.parse({
      ...prepared,
      sequence,
      reservation,
      run: null,
    });
    this.sql.exec(
      `INSERT INTO attempts(revision,version,sequence,assignment,wire,reservation,expires)
      VALUES(?,?,?,?,?,?,?)`,
      cursor.revision,
      cursor.version,
      sequence,
      row.assignment,
      row.wire,
      reservation,
      row.expires,
    );
    return row;
  }

  // Only a previously committed result can be acknowledged after lease expiry.
  matches(cursor: Entry, proof: { assignment: string; run: string }): boolean {
    const row = this.latest(cursor);
    return (
      !!row &&
      row.run !== null &&
      row.assignment === proof.assignment &&
      row.run === proof.run
    );
  }

  bind(
    cursor: Entry,
    assignment: string,
    run: string,
    mode: "claim" | "verify",
  ) {
    runId.parse(run);
    const row = this.latest(cursor);
    if (!row || row.assignment !== assignment || row.expires <= this.now())
      throw new AssignmentConflict("Inactive assignment");
    if (row.run === run) return;
    if (mode === "verify" || row.run)
      throw new AssignmentConflict("Run mismatch");
    this.sql.exec(
      "UPDATE attempts SET run=? WHERE assignment=? AND run IS NULL",
      run,
      assignment,
    );
  }
}
