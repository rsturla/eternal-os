import { z } from "zod";
import { digest, positiveInteger, sha } from "./evidence.ts";
import type { Change } from "./one-change.ts";

export interface BuildRequest {
  change: Change;
  version: number;
}

interface BuildOutput {
  root: string;
  snapshot: string;
}

export const buildRequest = z.strictObject({
  version: positiveInteger,
  change: z.strictObject({
    pr: positiveInteger,
    head: sha,
    parent: sha,
    policy: digest,
  }),
});

const buildOutput = z.object({
  root: digest,
  snapshot: digest,
});

const maxSuccessfulDigests = 64;

// One runner serves one repository and branch. Use the same identity for
// freshness checks, concurrent deliveries and completed work.
function requestKey({ version, change }: BuildRequest) {
  return JSON.stringify([
    version,
    change.pr,
    change.head,
    change.parent,
    change.policy,
  ]);
}

export function previewBuilder(services: {
  current: (pr: number) => Promise<BuildRequest | null>;
  build: (change: Change) => Promise<BuildOutput>;
}) {
  const successful = new Map<string, BuildOutput>();
  const building = new Map<string, Promise<BuildOutput | null>>();

  async function run({ change }: BuildRequest, key: string) {
    async function currentMatches() {
      const live = await services.current(change.pr);
      return live !== null && requestKey(live) === key;
    }

    if (!(await currentMatches())) return null;
    const cached = successful.get(key);
    if (cached) return cached;

    // Let the queue control redelivery. A failed read after a build should
    // never start a second build inside the same delivery.
    const output = Object.freeze(
      buildOutput.parse(await services.build({ ...change })),
    );
    if (!(await currentMatches())) return null;
    successful.set(key, output);
    if (successful.size > maxSuccessfulDigests) {
      const oldest = successful.keys().next();
      if (!oldest.done) successful.delete(oldest.value);
    }
    return output;
  }

  return async function receive(message: unknown) {
    const request = buildRequest.parse(message);
    const key = requestKey(request);
    const inFlight = building.get(key);
    if (inFlight) return inFlight;
    const work = run(request, key).finally(() => building.delete(key));
    building.set(key, work);
    return work;
  };
}
