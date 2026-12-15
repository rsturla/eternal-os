import { DurableObject } from "cloudflare:workers";
import type { Bindings } from "./env";
import { checkRevision } from "./github/pull-request";
import type { Delivery } from "./github/webhook";

type Outcome =
  | "observed"
  | "replan"
  | "duplicate"
  | "stale"
  | "rate-limited"
  | "unavailable";

export class Deliveries extends DurableObject<Bindings> {
  constructor(ctx: DurableObjectState, env: Bindings) {
    super(ctx, env);
    ctx.storage.sql.exec(`CREATE TABLE IF NOT EXISTS probes (
      assignment TEXT PRIMARY KEY, run TEXT UNIQUE NOT NULL, consumed INTEGER NOT NULL)`);
    ctx.storage.sql.exec(`CREATE TABLE IF NOT EXISTS observations (
      delivery TEXT PRIMARY KEY, body TEXT UNIQUE NOT NULL,
      pr INTEGER NOT NULL, head TEXT NOT NULL, base TEXT NOT NULL,
      observed INTEGER NOT NULL, tip TEXT)`);
    // Legacy rows retain their replay keys but have no verified branch tip.
    const columns = ctx.storage.sql
      .exec("PRAGMA table_info(observations)")
      .toArray();
    if (!columns.some((column) => column.name === "tip")) {
      ctx.storage.sql.exec("ALTER TABLE observations ADD COLUMN tip TEXT");
    }
  }

  consumed(assignment: string): boolean {
    return (
      this.ctx.storage.sql
        .exec("SELECT 1 FROM probes WHERE assignment=?", assignment)
        .toArray().length > 0
    );
  }

  consume(assignment: string, run: string, expires: number): boolean {
    const now = Date.now();
    if (now >= expires * 1000) return false;
    return (
      this.ctx.storage.sql
        .exec(
          "INSERT INTO probes (assignment,run,consumed) VALUES (?,?,?) ON CONFLICT DO NOTHING RETURNING run",
          assignment,
          run,
          now,
        )
        .toArray().length === 1
    );
  }

  async observe(event: Delivery): Promise<Outcome> {
    const { delivery, body, number, head, base } = event;
    const sql = this.ctx.storage.sql;
    if (
      sql
        .exec(
          "SELECT 1 FROM observations WHERE delivery=? OR body=?",
          delivery,
          body,
        )
        .toArray().length
    )
      return "duplicate";
    let tip: string;
    try {
      const result = await checkRevision(this.env, event);
      if (typeof result === "string") return result;
      tip = result.tip;
    } catch {
      return "unavailable";
    }
    // The GitHub read yields to other deliveries. The unique insert decides the winner.
    const inserted = sql
      .exec(
        "INSERT INTO observations (delivery,body,pr,head,base,observed,tip) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING RETURNING pr",
        delivery,
        body,
        number,
        head,
        base,
        Date.now(),
        tip,
      )
      .toArray();
    if (!inserted.length) return "duplicate";
    return base === tip ? "observed" : "replan";
  }
}
