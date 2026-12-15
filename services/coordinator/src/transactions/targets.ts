import { z } from "zod";
import type { Wave } from "../wave";
import { AssignmentConflict } from "./attempts";
import type { Entry } from "./journal";

const digest = z.string().regex(/^[0-9a-f]{64}$/);
const target = z.strictObject({
  name: z.string().min(1),
  platform: z.enum(["source", "x86_64", "aarch64"]),
  receipt: digest.nullable(),
  assignment: digest.nullable(),
});
export type Target = z.infer<typeof target>;
export type TargetResult = Pick<Target, "name" | "platform"> & {
  source: string | null;
  receipt: string;
};

// One immutable source receipt per recipe. Native results are valid only
// against that source and the same planner checkpoint and release reservation.
export class Targets {
  constructor(private sql: SqlStorage) {
    sql.exec(`CREATE TABLE IF NOT EXISTS build_targets (
      revision TEXT NOT NULL, version INTEGER NOT NULL, name TEXT NOT NULL,
      platform TEXT NOT NULL, receipt TEXT, assignment TEXT,
      PRIMARY KEY(revision, version, name, platform),
      UNIQUE(revision, version, receipt)) WITHOUT ROWID`);
  }

  initialize(cursor: Entry, plan: Wave) {
    if (plan.decision.action !== "build") return;
    this.sql.exec(
      `INSERT INTO build_targets(revision,version,name,platform)
       SELECT ?,?,p.value,a.value FROM json_each(?) p CROSS JOIN json_each(?) a`,
      cursor.revision,
      cursor.version,
      JSON.stringify(plan.decision.packages),
      JSON.stringify(["source", ...plan.arches]),
    );
  }

  inventory(cursor: Entry): Target[] {
    const rows = this.sql
      .exec(
        `SELECT name,platform,receipt,assignment FROM build_targets
       WHERE revision=? AND version=? ORDER BY name,platform`,
        cursor.revision,
        cursor.version,
      )
      .toArray();
    // Fail closed on a legacy journal with no pinned target set.
    if (!rows.length) throw new AssignmentConflict("Missing build targets");
    return rows.map((row) => target.parse(row));
  }

  record(cursor: Entry, assignment: string, result: TargetResult) {
    const { name, platform, source, receipt } = result;
    digest.parse(receipt);
    const [row] = this.sql
      .exec(
        `SELECT t.receipt, t.assignment, s.receipt AS source
       FROM build_targets t JOIN build_targets s USING(revision,version,name)
       WHERE t.revision=? AND t.version=? AND t.name=? AND t.platform=? AND s.platform='source'`,
        cursor.revision,
        cursor.version,
        name,
        platform,
      )
      .toArray();
    if (!row) throw new AssignmentConflict("Unexpected build target");
    if (
      platform === "source" ? source !== null : !source || source !== row.source
    )
      throw new AssignmentConflict("Source receipt mismatch");
    if (row.receipt !== null) {
      if (row.receipt === receipt && row.assignment === assignment) return;
      throw new AssignmentConflict("Conflicting target receipt");
    }
    this.sql.exec(
      `UPDATE build_targets SET receipt=?,assignment=?
       WHERE revision=? AND version=? AND name=? AND platform=? AND receipt IS NULL`,
      receipt,
      assignment,
      cursor.revision,
      cursor.version,
      name,
      platform,
    );
  }
}
