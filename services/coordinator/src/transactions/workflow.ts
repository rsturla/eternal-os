import {
  WorkflowEntrypoint,
  type WorkflowEvent,
  type WorkflowStep,
} from "cloudflare:workers";
import type { Bindings } from "../env";

type Input = { sha: string };
const retry = {
  retries: { limit: 3, delay: "5 seconds", backoff: "exponential" },
  timeout: "30 seconds",
} as const;

export function instanceId(sha: string) {
  return "dispatch-fixture-" + sha;
}

// Only the Durable Object may dispatch, retry and verify. A Workflow step can
// be replayed after its side effect, so it must reuse the same ledger.
export async function supervise(
  env: Bindings,
  sha: string,
  step: WorkflowStep,
) {
  if (!/^[a-f0-9]{40}$/.test(sha) || env.DISPATCH_PROBE_SHA !== sha)
    return { state: "blocked", sha };
  const ledger = () => env.DELIVERIES.getByName("dispatch-fixture:" + sha);
  const started = await step.do(
    "Start or recover dispatch",
    retry,
    async () => {
      const launch = await ledger().launchFixture(sha);
      return launch !== null;
    },
  );
  if (!started) return { state: "blocked", sha };
  // Cover three 15-minute dispatch leases and the final GitHub verification
  // budget. The Durable Object alarm runs independently of these sleeps.
  const delays = [
    "10 seconds",
    "20 seconds",
    "30 seconds",
    "1 minute",
  ] as const;
  for (let check = 0; check <= 25; check++) {
    const result = await step.do(
      `Read verification ${check}`,
      retry,
      async () => {
        const current = await ledger().fixtureReview();
        if (!current) return null;
        const { assignment, run, sha, state, attempts } = current;
        return { assignment, run, sha, state, attempts };
      },
    );
    if (!result || result.sha !== sha) return { state: "blocked", sha };
    if (result.state !== "pending") return result;
    if (check === 25) break;
    await step.sleep(
      `Wait for verification ${check}`,
      delays[check] ?? "3 minutes",
    );
  }
  return { state: "blocked", sha };
}

export class StagingTransaction extends WorkflowEntrypoint<Bindings, Input> {
  override async run(event: WorkflowEvent<Input>, step: WorkflowStep) {
    if (event.instanceId !== instanceId(event.payload.sha))
      return { state: "blocked" };
    return supervise(this.env, event.payload.sha, step);
  }
}
