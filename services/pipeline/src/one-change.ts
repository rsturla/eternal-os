import type { Admission, Candidate, Proof } from "./evidence.ts";
import type { Outcome } from "./writer.ts";

export interface Change {
  pr: number;
  head: string;
  parent: string;
  policy: string;
}

export interface QueueStatus {
  version: number;
  base: string;
  parent: string;
  head: { id: number; tip: string } | undefined;
  intent?: number | undefined;
  frozen?: { id: number; tip: string } | undefined;
}

export interface WriterService {
  status(): Promise<QueueStatus>;
  propose(version: number, input: unknown): Promise<Candidate>;
  invalidate(attempt: number): Promise<number>;
  admit(attempt: number): Promise<Outcome>;
}

export interface BuildResult {
  root: string;
  snapshot: string;
  rpm: string;
}

export interface ValidatorService {
  stage(attempt: number, proof: Proof): Promise<void>;
}

export interface ChangeServices {
  writer: WriterService;
  resolveRpmRun?: (pr: number, head: string) => Promise<number>;
  // Trusted preparer must bind the reviewed head to the current base.
  prepare?: (base: string, head: string) => Promise<string>;
  validator: ValidatorService;
  sign: (admission: Admission) => Promise<Proof>;
  build: (candidate: Candidate) => Promise<BuildResult>;
  prepareRelease: (admission: Admission, rpm: string) => Promise<void>;
  reconcile: () => Promise<void>;
}

// Start with an idle queue. Return unconfirmed outcomes to the caller.
// A changed base after landing stops publication without retrying the push.
export async function runChange(
  change: Change,
  services: ChangeServices,
): Promise<Outcome> {
  const idle = async () => {
    const state = await services.writer.status();
    if (state.head || state.intent !== undefined || state.frozen) {
      throw new Error("one-change coordinator requires an idle queue");
    }
    return state;
  };
  let initial = await idle();
  let prepared = change.head;
  if (services.prepare) {
    prepared = await services.prepare(initial.base, change.head);
    // A predecessor may have landed while Git was preparing the tree.
    // Recompute once before reserving. The proposal version fences any
    // further race. Never retry a proposal or an uncertain admission.
    const current = await idle();
    if (current.base !== initial.base) {
      prepared = await services.prepare(current.base, change.head);
    }
    initial = current;
  } else if (change.parent !== initial.base) {
    throw new Error("stale parent");
  }

  const rpmRun = await services.resolveRpmRun?.(change.pr, change.head);
  const proposal = {
    parent: initial.base,
    commits: [prepared],
    heads: [
      {
        pr: change.pr,
        head: change.head,
        ...(rpmRun === undefined ? {} : { rpmRun }),
      },
    ],
    policy: change.policy,
  };
  const candidate = await services.writer.propose(initial.version, proposal);

  let admission: Admission;
  let result: BuildResult;
  try {
    result = await services.build(candidate);
    admission = { ...candidate, root: result.root, snapshot: result.snapshot };
    // Persist the native index before issuing short-lived proofs or sending Git.
    await services.prepareRelease(admission, result.rpm);
    const proof = await services.sign(admission);
    await services.validator.stage(candidate.attempt, proof);
  } catch (error) {
    // The writer atomically refuses to invalidate a pending or frozen push.
    try {
      await services.writer.invalidate(candidate.attempt);
    } catch (cleanupError) {
      throw new AggregateError(
        [error, cleanupError],
        "Candidate preparation and queue cleanup both failed",
        { cause: error },
      );
    }
    throw error;
  }

  // From here on, a lost response may hide a successful push.
  const outcome = await services.writer.admit(candidate.attempt);
  if (outcome !== "landed") return outcome;

  const final = await services.writer.status();
  if (final.base !== prepared || final.frozen || final.intent !== undefined)
    throw new Error("landing no longer current");
  // A lost notification is recoverable from the staged files and confirmed writer state.
  await services.reconcile();
  return outcome;
}
