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

const buildRequest = z.strictObject({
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

async function requestDigest({ version, change }: BuildRequest) {
  const canonical = JSON.stringify([
    version,
    change.pr,
    change.head,
    change.parent,
    change.policy,
  ]);
  const bytes = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(canonical),
  );
  return digest.parse(
    Array.from(new Uint8Array(bytes), (byte) =>
      byte.toString(16).padStart(2, "0"),
    ).join(""),
  );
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
    const key = await requestDigest(request);
    const inFlight = building.get(key);
    if (inFlight) return inFlight;
    const work = run(request, key).finally(() => building.delete(key));
    building.set(key, work);
    return work;
  };
}
