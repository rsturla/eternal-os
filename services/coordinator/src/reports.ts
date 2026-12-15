import type { Bindings } from "./env";
import { reportObservation } from "./github/checks";
import { checkRevision } from "./github/pull-request";

type Report = {
  delivery: string;
  number: number;
  head: string;
  base: string;
  attempts: number;
};
const retrySeconds = [30, 120, 600, 1800];

export class Reports {
  constructor(private storage: DurableObjectStorage) {
    storage.sql.exec(`CREATE TABLE IF NOT EXISTS reports (
      delivery TEXT PRIMARY KEY, pr INTEGER NOT NULL, status TEXT NOT NULL,
      attempts INTEGER NOT NULL DEFAULT 0, due INTEGER, check_id INTEGER)`);
    storage.sql.exec(
      "CREATE INDEX IF NOT EXISTS reports_due ON reports(due) WHERE due IS NOT NULL",
    );
    storage.sql.exec(
      "CREATE UNIQUE INDEX IF NOT EXISTS reports_pending ON reports(pr) WHERE status='pending'",
    );
  }

  // Called in the same SQLite transaction as the immutable observation.
  enqueue(delivery: string, pr: number) {
    this.storage.sql.exec(
      "UPDATE reports SET status='superseded',due=NULL WHERE pr=? AND status='pending'",
      pr,
    );
    this.storage.sql.exec(
      "INSERT INTO reports(delivery,pr,status,due) VALUES (?,?,'pending',?)",
      delivery,
      pr,
      Date.now(),
    );
  }

  private pending(delivery: string) {
    return (
      this.storage.sql
        .exec(
          "SELECT 1 FROM reports WHERE delivery=? AND status='pending'",
          delivery,
        )
        .toArray().length === 1
    );
  }

  private async publish(env: Bindings, row: Report) {
    const current = await checkRevision(env, row);
    if (current === "stale") return "stale";
    if (typeof current === "string") throw new Error(current);
    return reportObservation(env, row, current.tip, () =>
      this.pending(row.delivery),
    );
  }

  async drain(env: Bindings) {
    const sql = this.storage.sql;
    const [row] = sql
      .exec<Report>(
        `SELECT r.delivery, r.pr AS number, o.head, o.base, r.attempts
      FROM reports r JOIN observations o ON o.delivery=r.delivery
      WHERE r.due <= ? ORDER BY r.due LIMIT 1`,
        Date.now(),
      )
      .toArray();
    if (row) {
      // Arm a recovery wakeup before crossing the network boundary.
      await this.storage.setAlarm(Date.now() + 60000);
      try {
        const result = await this.publish(env, row);
        if (result !== undefined)
          sql.exec(
            `UPDATE reports SET status=?, check_id=?, due=NULL, attempts=attempts+1
            WHERE delivery=? AND status='pending'`,
            result === "stale" ? "stale" : "reported",
            result === "stale" ? null : result,
            row.delivery,
          );
      } catch {
        const delay = retrySeconds[row.attempts];
        sql.exec(
          `UPDATE reports SET status=?, due=?, attempts=attempts+1 WHERE delivery=? AND status='pending'`,
          delay ? "pending" : "blocked",
          delay ? Date.now() + 1000 * delay : null,
          row.delivery,
        );
        if (!delay) console.warn("Staging report blocked", row.delivery);
      }
    }
    const { due } = sql
      .exec<{ due: number | null }>("SELECT min(due) AS due FROM reports")
      .one();
    if (due === null) await this.storage.deleteAlarm();
    else await this.storage.setAlarm(Math.max(Date.now() + 1000, due));
  }
}
