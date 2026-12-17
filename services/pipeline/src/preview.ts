import { DurableObject } from "cloudflare:workers";
import type { Change } from "./one-change.ts";
import { readChange, type PullRequestEnv } from "./pull-request.ts";
import type { Delivery } from "./webhook.ts";

const HISTORY_LIMIT = 100;
const RETRY_DELAY_MS = 1_000;
const MAX_RETRY_DELAY_MS = 60_000;

interface Pending {
  id: string;
  digest: string;
  retries: number;
}

interface State {
  pr: number;
  history: string[];
  pending: Pending | undefined;
  result:
    | { state: "ready"; change: Change }
    | { state: "ignored"; change: null }
    | undefined;
}

export type PreviewStatus = {
  state: "pending" | "ready" | "ignored";
  change: Change | null;
};

function retryDelay(retries: number) {
  return Math.min(
    MAX_RETRY_DELAY_MS,
    RETRY_DELAY_MS * 2 ** Math.min(retries, 20),
  );
}

function sameDelivery(pending: Pending, delivery: Delivery) {
  return pending.id === delivery.id && pending.digest === delivery.digest;
}

// One object per PR refreshes an advisory preview. GitHub, not the webhook,
// remains authoritative; a newer delivery can supersede an in-flight read.
export class Preview extends DurableObject<PullRequestEnv> {
  async receive(delivery: Delivery): Promise<void> {
    await this.ctx.storage.transaction(async (txn) => {
      const state = await txn.get<State>("state");
      if (state?.pr !== undefined && state.pr !== delivery.pr)
        throw new Error("pull request mismatch");

      const current = state ?? {
        pr: delivery.pr,
        history: [],
        pending: undefined,
        result: undefined,
      };
      if (current.history.includes(delivery.digest)) return;

      current.history = [delivery.digest, ...current.history].slice(
        0,
        HISTORY_LIMIT,
      );
      current.pending = {
        id: delivery.id,
        digest: delivery.digest,
        retries: 0,
      };
      current.result = undefined;
      await txn.put("state", current);
      await txn.setAlarm(Date.now());
    });
  }

  async status(): Promise<PreviewStatus | null> {
    const state = await this.ctx.storage.get<State>("state");
    if (state?.pending) return { state: "pending", change: null };
    if (state?.result) return { ...state.result };
    return null;
  }

  async alarm() {
    const state = await this.ctx.storage.get<State>("state");
    if (!state?.pending) return;

    const delivery: Delivery = {
      pr: state.pr,
      id: state.pending.id,
      digest: state.pending.digest,
    };
    let change: Change | null;
    try {
      change = await readChange(this.env, state.pr);
    } catch {
      await this.ctx.storage.transaction(async (txn) => {
        const current = await txn.get<State>("state");
        if (!current?.pending || !sameDelivery(current.pending, delivery))
          return;
        const retries = current.pending.retries + 1;
        current.pending = { ...current.pending, retries };
        const nextRetryAt = Date.now() + retryDelay(retries);
        await txn.setAlarm(nextRetryAt);
        await txn.put("state", current);
      });
      return;
    }

    await this.ctx.storage.transaction(async (txn) => {
      const current = await txn.get<State>("state");
      if (!current?.pending || !sameDelivery(current.pending, delivery)) return;
      current.result =
        change === null
          ? { state: "ignored", change: null }
          : { state: "ready", change };
      current.pending = undefined;
      await txn.put("state", current);
      await txn.deleteAlarm();
    });
  }
}
