import { z } from "zod";
import {
  digest,
  positiveInteger,
  proposal,
  requireState,
  sha,
  type Admission,
} from "./evidence.ts";

const artifactDigest = z.string().regex(/^sha256:[a-f0-9]{64}$/);
const release = z.object({
  run: positiveInteger,
  id: positiveInteger,
  digest: artifactDigest,
  source: sha,
  inputs: positiveInteger,
  pool: artifactDigest,
  state: digest,
});
const preparation = z.object({
  head: sha,
  base: sha,
  tree: sha,
  parent: z.string().min(1),
  lint: positiveInteger,
  landing: proposal.shape.commits.optional(),
  candidate: release.nullable(),
});

const candidate = proposal.extend({ attempt: positiveInteger });
export type Prepared = ReturnType<typeof preparedRelease>;

export function preparedRelease(input: unknown, record: unknown) {
  const change = candidate.parse(input);
  const [pr] = change.heads;
  requireState(
    pr?.rpmRun &&
      change.heads.length === 1 &&
      !change.commits.includes(change.parent) &&
      new Set(change.commits).size === change.commits.length,
    "expected one PR with unique commits",
  );
  const { state } = z
    .object({
      state: z.object({
        commit: sha,
        generation: z.string().min(1),
        unpublished: z.array(z.unknown()).max(0),
        ready: z.record(z.string(), z.unknown()),
        attempts: z.record(z.string(), z.unknown()),
      }),
    })
    .parse(record);
  requireState(
    state.ready[pr.pr] && state.attempts[pr.pr],
    "no current preparation",
  );
  const ready = preparation.parse(state.ready[pr.pr]);
  const attempt = z
    .object({
      head: sha,
      base: sha,
      tree: sha,
      source: sha,
      run: positiveInteger,
      accepted: z.literal(true),
      generation: z.string(),
      ref: z.string(),
    })
    .parse(state.attempts[pr.pr]);
  requireState(
    (ready.landing
      ? attempt.ref !== "" &&
        attempt.source !== pr.head &&
        attempt.source === ready.landing.at(-1) &&
        ready.landing.length === change.commits.length &&
        ready.landing.every((oid, i) => oid === change.commits[i])
      : change.commits.at(-1) === pr.head) &&
      state.commit === change.parent &&
      ready.base === state.commit &&
      ready.head === pr.head &&
      ready.parent === state.generation &&
      attempt.tree === ready.tree &&
      attempt.run === ready.lint &&
      attempt.head === pr.head &&
      attempt.base === state.commit &&
      attempt.generation === state.generation &&
      (attempt.ref === ""
        ? attempt.source === pr.head &&
          ready.candidate === null &&
          ready.lint === pr.rpmRun
        : attempt.ref ===
          "ci/rebuild/" +
            pr.pr +
            "/" +
            state.commit +
            "/" +
            attempt.source +
            "/" +
            pr.head) &&
      (!ready.candidate || ready.candidate.source === attempt.source),
    "stale preparation",
  );
  return { change, ready, source: attempt.source, ref: attempt.ref };
}

async function hash(value: unknown) {
  const bytes = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(JSON.stringify(value)),
  );
  return Array.from(new Uint8Array(bytes), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
}

export async function statement(input: Prepared): Promise<Admission> {
  const { change, ready, source, ref } = input;
  const root = await hash({
    format: "prepared-release-v1",
    ready,
    source,
    ref,
  });
  const snapshot =
    ready.candidate?.digest.slice(7) ?? (await hash({ empty: true, root }));
  return { ...change, root, snapshot };
}

export async function currentPreparation(
  input: unknown,
  request: typeof fetch,
) {
  const response = await request("https://preparations.internal/integration", {
    redirect: "manual",
    method: "GET",
    signal: AbortSignal.timeout(5000),
  });
  requireState(response.ok, "cannot read preparation");
  return preparedRelease(input, await response.json());
}
