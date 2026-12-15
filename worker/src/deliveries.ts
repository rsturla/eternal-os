import { DurableObject } from "cloudflare:workers";
import type { Bindings } from "./env";
import { checkRevision } from "./github/pull-request";
import type { Delivery } from "./github/webhook";

type Outcome =
  "observed" | "duplicate" | "stale" | "rate-limited" | "unavailable";

export class Deliveries extends DurableObject<Bindings> {
  constructor(ctx: DurableObjectState, env: Bindings) {
    super(ctx, env);
    ctx.storage.sql.exec(`CREATE TABLE IF NOT EXISTS observations (
      delivery TEXT PRIMARY KEY, body TEXT UNIQUE NOT NULL,
      pr INTEGER NOT NULL, head TEXT NOT NULL, base TEXT NOT NULL,
      observed INTEGER NOT NULL)`);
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
    try {
      const result = await checkRevision(this.env, event);
      if (result !== "current") return result;
    } catch {
      return "unavailable";
    }
    // The GitHub read yields to other deliveries. The unique insert decides the winner.
    const inserted = sql
      .exec(
        "INSERT INTO observations (delivery,body,pr,head,base,observed) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING RETURNING pr",
        delivery,
        body,
        number,
        head,
        base,
        Date.now(),
      )
      .toArray();
    return inserted.length ? "observed" : "duplicate";
  }
}
