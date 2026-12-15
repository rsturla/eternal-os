import { z } from "zod";
import { digest, read } from "../identity";
import { Journal } from "../transactions/journal";

const git = z.string().regex(/^[0-9a-f]{40}$/);
const hash = z.string().regex(/^[0-9a-f]{64}$/);
const point = z.strictObject({ commit: git, tree: git, generation: hash });
const request = z.strictObject({
  intent: hash,
  base: git,
  revision: z.string(),
  evidence: hash,
});
const merge = z.strictObject({
  intent: hash,
  pr: z.string().regex(/^[1-9][0-9]*$/),
  head: git,
  parent: git,
  tree: git,
  commit: git,
});
type Point = z.infer<typeof point>;
type Admission = z.infer<typeof request>;
const prepared = request.extend({ generation: hash });
type Confirmation = z.infer<typeof merge>;

// One instance per repository. Only trusted adapters may provide the verified
// baseline, admission manifest and GitHub first-parent history. No HTTP route.
export class IntegrationLedger {
  private sql: SqlStorage;
  private journal: Journal;

  constructor(
    private storage: DurableObjectStorage,
    readonly repository: string,
  ) {
    this.sql = storage.sql;
    this.journal = new Journal(storage);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS integrated (
      sequence INTEGER PRIMARY KEY, sha TEXT UNIQUE NOT NULL, tree TEXT NOT NULL,
      generation TEXT NOT NULL, intent TEXT UNIQUE, confirmation TEXT)`);
    this.sql.exec(`CREATE TABLE IF NOT EXISTS admissions (
      intent TEXT PRIMARY KEY, proposal TEXT, cancelled INTEGER NOT NULL
    ) WITHOUT ROWID`);
  }

  latest(): Point | undefined {
    const [row] = this.sql
      .exec(
        'SELECT sha AS "commit", tree, generation FROM integrated ORDER BY sequence DESC LIMIT 1',
      )
      .toArray();
    return row && point.parse(row);
  }

  initialize(baseline: Point): void {
    const initial = point.parse(baseline);
    const previous = this.latest();
    if (previous) {
      if (JSON.stringify(previous) !== JSON.stringify(initial))
        throw new Error("Integration already initialized");
      return;
    }
    this.sql.exec(
      "INSERT INTO integrated(sha,tree,generation) VALUES(?,?,?)",
      initial.commit,
      initial.tree,
      initial.generation,
    );
  }

  // An intent identifies one enrollment, even when a user later queues the
  // same head again. Keep a cancellation that arrives before preparation.
  cancel(intent: string): void {
    this.sql.exec(
      `INSERT INTO admissions(intent,cancelled) VALUES(?,1)
      ON CONFLICT(intent) DO UPDATE SET cancelled=1`,
      hash.parse(intent),
    );
  }

  private pending(intent: string): z.infer<typeof prepared> | undefined {
    const [row] = this.sql
      .exec("SELECT proposal,cancelled FROM admissions WHERE intent=?", intent)
      .toArray();
    if (!row) return;
    if (row.cancelled) throw new Error("Cancelled admission");
    return prepared.parse(JSON.parse(String(row.proposal)));
  }

  async prepare(value: Admission): Promise<void> {
    const proposal = request.parse(value);
    const revision = read(proposal.revision);
    if (
      revision.schema !== "revision/v1" ||
      revision.repository !== this.repository
    )
      throw new Error("Foreign revision");
    const id = await digest(revision);
    this.storage.transactionSync(() => {
      const parent = this.latest();
      if (
        !parent ||
        parent.commit !== proposal.base ||
        parent.generation !== revision.baseline
      )
        throw new Error("Stale integration base");
      const generation = this.journal.generation(
        id,
        proposal.evidence,
        parent.generation,
      );
      const encoded = JSON.stringify({ ...proposal, generation });
      const existing = this.pending(proposal.intent);
      if (existing) {
        if (JSON.stringify(existing) !== encoded)
          throw new Error("Conflicting admission");
        return;
      }
      this.sql.exec(
        "INSERT INTO admissions(intent,proposal,cancelled) VALUES(?,?,0)",
        proposal.intent,
        encoded,
      );
    });
  }

  // A missing push delivery can be replayed from authenticated main history.
  // Confirm the exact resulting tree, never the PR's pre-rebase commit SHA.
  confirm(value: Confirmation): "advanced" | "duplicate" {
    const event = merge.parse(value);
    return this.storage.transactionSync(() => {
      const [seen] = this.sql
        .exec(
          "SELECT confirmation FROM integrated WHERE intent=?",
          event.intent,
        )
        .toArray();
      if (seen) {
        if (seen.confirmation !== JSON.stringify(event))
          throw new Error("Conflicting confirmation");
        return "duplicate";
      }
      const proposal = this.pending(event.intent);
      if (
        !proposal ||
        proposal.base !== event.parent ||
        this.latest()?.commit !== event.parent
      )
        throw new Error("Unknown or stale admission");
      const revision = read(proposal.revision);
      if (
        revision.schema !== "revision/v1" ||
        revision.pr !== event.pr ||
        revision.head !== event.head ||
        revision.tree !== event.tree
      )
        throw new Error("Merged revision differs from admission");
      this.sql.exec(
        `INSERT INTO integrated(sha,tree,generation,intent,confirmation)
        VALUES(?,?,?,?,?)`,
        event.commit,
        event.tree,
        proposal.generation,
        event.intent,
        JSON.stringify(event),
      );
      return "advanced";
    });
  }
}
