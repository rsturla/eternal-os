import type { Step } from "./github.ts";

export type Cursor = Step & { child?: string };

// An unconfirmed POST might have started a run. Never blindly send it again.
export function transition(last: Cursor | undefined, step: Step) {
  if (!last) return step.caller === step.root ? "dispatch" : "reject";
  if (!last.child || last.sha !== step.sha || last.root !== step.root)
    return "reject";
  if (
    last.caller === step.caller &&
    last.wave === step.wave &&
    last.phase === step.phase
  )
    return "repeat";
  return last.phase === "build" &&
    last.child === step.caller &&
    step.wave === last.wave + 1
    ? "dispatch"
    : "reject";
}
