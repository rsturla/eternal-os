import { z } from "zod";
import type { Bindings } from "../env";
import { headers, installationToken } from "./client";

// Only failures before the dispatch POST are safe to retry immediately.
export class DispatchPreflightError extends Error {
  constructor(readonly stage: "installation" | "branch") {
    super("Cannot verify staging " + stage);
  }
}

const branch = "build-infrastructure";
const workflow = "coordinator.yml";
const responseSchema = z.object({ workflow_run_id: z.int().positive() });

// Only the fixed, checkout-free fixture job is reachable through this adapter.
// GitHub takes a branch name. The runner must independently prove the pinned SHA.
export async function dispatchFixture(
  env: Bindings,
  assignment: string,
): Promise<string> {
  const sha = env.DISPATCH_PROBE_SHA;
  if (!sha || !/^[0-9a-f]{40}$/.test(sha) || !/^[0-9a-f]{64}$/.test(assignment))
    throw new Error("Invalid fixture request");
  const token = await installationToken(env, "actions").catch(() => undefined);
  if (!token) throw new DispatchPreflightError("installation");
  const base = `https://api.github.com/repos/${env.REPOSITORY}`;
  const options = {
    redirect: "manual" as const,
    signal: AbortSignal.timeout(6000),
    headers: {
      ...headers,
      Authorization: "Bearer " + token,
      "X-GitHub-Api-Version": "2026-03-10",
      "Content-Type": "application/json",
    },
  };
  try {
    const ref = await fetch(base + "/git/ref/heads/" + branch, options);
    if (!ref.ok) throw new Error("Cannot verify staging ref");
    z.object({
      ref: z.literal("refs/heads/" + branch),
      object: z.object({ type: z.literal("commit"), sha: z.literal(sha) }),
    }).parse(await ref.json());
  } catch {
    throw new DispatchPreflightError("branch");
  }
  const response = await fetch(
    `${base}/actions/workflows/${workflow}/dispatches`,
    {
      ...options,
      method: "POST",
      body: JSON.stringify({ ref: branch, inputs: { assignment } }),
    },
  );
  if (response.status !== 200) throw new Error("Dispatch not confirmed");
  return String(responseSchema.parse(await response.json()).workflow_run_id);
}
