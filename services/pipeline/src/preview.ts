import { DurableObject } from "cloudflare:workers";
import type { BuildRequest } from "./preview-build.ts";
import type { Change } from "./one-change.ts";
import {
  RetryableRead,
  readChange,
  type PullRequestEnv,
} from "./pull-request.ts";
import type { Delivery } from "./webhook.ts";

const HISTORY_LIMIT = 100;
const pendingLimitMs = 5 * 60_000;
const retryDelays = [1000, 5000, 30000];

type Result =
  | { state: "ready"; change: Change }
  | { state: "ignored" | "failed"; change: null };

interface State {
  pr: number;
  history: string[];
  version: number;
  retries: number;
  deadline: number;
  result: Result | null;
  dispatch?: { state: "pending" | "sent" | "failed"; retries: number };
}

type PreviewEnv = PullRequestEnv & {
  PREVIEW_BUILDS?: Queue<BuildRequest>;
};

// One object per PR refreshes an advisory preview. GitHub, not the webhook,
// remains authoritative; a newer delivery can supersede an in-flight read.
export class Preview extends DurableObject<PreviewEnv> {
  async receive(delivery: Delivery): Promise<void> {
    await this.ctx.storage.transaction(async (txn) => {
      const state = await txn.get<State>("state");
      if (state?.pr !== undefined && state.pr !== delivery.pr)
        throw new Error("pull request mismatch");

      const history = state?.history ?? [];
      if (history.includes(delivery.digest)) return;
      const current: State = {
        pr: delivery.pr,
        history: [delivery.digest, ...history].slice(0, HISTORY_LIMIT),
        version: (state?.version ?? 0) + 1,
        retries: 0,
        deadline: Date.now() + pendingLimitMs,
        result: null,
      };
      await txn.put("state", current);
      await txn.setAlarm(Date.now());
    });
  }

  async status() {
    const state = await this.ctx.storage.get<State>("state");
    if (!state) return null;
    if (state.result) return state.result;
    // Storage failures can exhaust platform retries before an alarm saves a result.
    return {
      state: Date.now() < state.deadline ? "pending" : "failed",
      change: null,
    };
  }

  async alarm() {
    const state = await this.ctx.storage.get<State>("state");
    if (!state) return;
    if (state.result) {
      try {
        await this.#dispatch(state);
      } catch (error) {
        console.error(
          JSON.stringify({
            event: "preview-dispatch-error",
            pr: state.pr,
            version: state.version,
          }),
        );
        throw error; // Keep the platform's alarm retry for storage errors.
      }
      return;
    }
    if (Date.now() >= state.deadline) return;

    let result: Result;
    let delay: number | undefined;
    try {
      const change = await readChange(this.env, state.pr);
      result = change
        ? { state: "ready", change }
        : { state: "ignored", change: null };
    } catch (error) {
      if (error instanceof RetryableRead) delay = retryDelays[state.retries];
      result = { state: "failed", change: null };
    }

    const committedResult = await this.ctx.storage.transaction(async (txn) => {
      const current = await txn.get<State>("state");
      // Even a replay after digest eviction must supersede the earlier read.
      if (
        current?.version !== state.version ||
        current.result ||
        current.retries !== state.retries
      )
        return;
      if (Date.now() >= current.deadline) {
        current.result = { state: "failed", change: null };
      } else if (delay !== undefined) {
        current.retries++;
        await txn.setAlarm(Date.now() + delay);
      } else {
        current.result = result;
        if (this.env.PREVIEW_BUILDS && result.state === "ready") {
          current.dispatch = {
            state: "pending",
            retries: 0,
          };
          await txn.setAlarm(Date.now());
        }
      }
      await txn.put("state", current);
      return current.result?.state;
    });

    if (committedResult) {
      console.info(
        JSON.stringify({
          event: "pr-preview",
          pr: state.pr,
          version: state.version,
          state: committedResult,
        }),
      );
    }
  }

  async buildRequest(): Promise<BuildRequest | null> {
    const state = await this.ctx.storage.get<State>("state");
    return state?.result?.state === "ready"
      ? { change: state.result.change, version: state.version }
      : null;
  }

  async #dispatch(state: State) {
    const queue = this.env.PREVIEW_BUILDS;
    if (
      !queue ||
      state.result?.state !== "ready" ||
      state.dispatch?.state !== "pending"
    )
      return;
    const { retries } = state.dispatch;
    let sent = false;
    try {
      await queue.send(
        { change: state.result.change, version: state.version },
        { contentType: "json" },
      );
      sent = true;
    } catch {
      // A lost acknowledgment may redeliver the same version.
    }

    const failed = await this.ctx.storage.transaction(async (txn) => {
      const current = await txn.get<State>("state");
      if (
        current?.version !== state.version ||
        current.dispatch?.state !== "pending" ||
        current.dispatch.retries !== retries
      )
        return;

      const delay = retryDelays[retries];
      if (sent) current.dispatch.state = "sent";
      else if (delay === undefined) current.dispatch.state = "failed";
      else {
        current.dispatch.retries++;
        await txn.setAlarm(Date.now() + delay);
      }
      await txn.put("state", current);
      return current.dispatch.state === "failed";
    });
    if (failed) {
      console.error(
        JSON.stringify({
          event: "preview-dispatch-failed",
          pr: state.pr,
          version: state.version,
        }),
      );
    }
  }
}
