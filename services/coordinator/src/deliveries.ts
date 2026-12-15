import {
  prepareFixture,
  claimFixture,
  launchFixture,
} from "./transactions/fixture";
import { DurableObject } from "cloudflare:workers";
import type { Bindings } from "./env";
import { checkRevision } from "./github/pull-request";
import { Reports } from "./reports";
import type { Delivery } from "./github/webhook";

export type Outcome =
  | "observed"
  | "replan"
  | "duplicate"
  | "stale"
  | "rate-limited"
  | "unavailable";

export class Deliveries extends DurableObject<Bindings> {
  private readonly reports: Reports;

  constructor(ctx: DurableObjectState, env: Bindings) {
    super(ctx, env);
    this.reports = new Reports(ctx.storage);
    ctx.storage.sql.exec(`CREATE TABLE IF NOT EXISTS probes (
      assignment TEXT PRIMARY KEY, run TEXT UNIQUE NOT NULL, consumed INTEGER NOT NULL)`);
    ctx.storage.sql.exec(`CREATE TABLE IF NOT EXISTS observations (
      delivery TEXT PRIMARY KEY, body TEXT UNIQUE NOT NULL,
      pr INTEGER NOT NULL, head TEXT NOT NULL, base TEXT NOT NULL,
      observed INTEGER NOT NULL, tip TEXT)`);
    ctx.storage.sql.exec(
      "CREATE INDEX IF NOT EXISTS observations_pr ON observations(pr)",
    );
    // Legacy rows retain their replay keys but have no verified branch tip.
    const columns = ctx.storage.sql
      .exec("PRAGMA table_info(observations)")
      .toArray();
    if (!columns.some((column) => column.name === "tip")) {
      ctx.storage.sql.exec("ALTER TABLE observations ADD COLUMN tip TEXT");
    }
  }

  async prepareFixture() {
    return (await prepareFixture(this.ctx.storage.sql)).assignment;
  }

  launchFixture() {
    return launchFixture(this.ctx.storage.sql, this.env);
  }
  claimFixture(assignment: string, run: string) {
    return claimFixture(this.ctx.storage.sql, assignment, run);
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

  async alarm() {
    if (this.env.SHADOW_CHECKS === true) await this.reports.drain(this.env);
  }

  async observe(
    event: Delivery | Omit<Delivery, "head" | "base">,
  ): Promise<Outcome> {
    const { delivery, body, number } = event;
    const { storage } = this.ctx;
    const sql = storage.sql;
    const seen = () =>
      sql
        .exec(
          "SELECT 1 FROM observations WHERE delivery=? OR body=?",
          delivery,
          body,
        )
        .toArray().length > 0;
    const latest = () =>
      sql
        .exec<{ delivery: string }>(
          "SELECT delivery FROM observations WHERE pr=? ORDER BY rowid DESC LIMIT 1",
          number,
        )
        .toArray()[0]?.delivery;

    // GitHub reads yield to other deliveries. Revalidate if another head won.
    for (let attempt = 0; attempt < 2; attempt++) {
      if (seen()) return "duplicate";
      const previous = latest();
      let current;
      try {
        const result = await checkRevision(this.env, event);
        if (typeof result === "string") return result;
        current = result;
      } catch {
        return "unavailable";
      }
      const { head, tip } = current;
      const base = "base" in event ? event.base : current.base;
      const enabled = this.env.SHADOW_CHECKS === true;
      if (
        enabled &&
        ((await storage.getAlarm()) ?? Infinity) > Date.now() + 1000
      )
        await storage.setAlarm(Date.now() + 1000);
      if (seen()) return "duplicate";
      if (latest() !== previous) continue;
      storage.transactionSync(() => {
        sql.exec(
          "INSERT INTO observations (delivery,body,pr,head,base,observed,tip) VALUES (?, ?, ?, ?, ?, ?, ?)",
          delivery,
          body,
          number,
          head,
          base,
          Date.now(),
          tip,
        );
        if (enabled) this.reports.enqueue(delivery, number);
      });
      return base === tip ? "observed" : "replan";
    }
    return "unavailable";
  }
}
