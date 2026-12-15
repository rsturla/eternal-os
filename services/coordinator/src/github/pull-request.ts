import type { Bindings } from "../env";
import { readRevision } from "./client";
import { z } from "zod";

const repository = z.object({ id: z.int().positive() });
const gitRef = z.object({
  repo: repository,
  sha: z.string().regex(/^[0-9a-f]{40}$/),
});
const pullRequest = z.object({
  state: z.literal("open"),
  draft: z.literal(false),
  base: gitRef.extend({ ref: z.literal("main") }),
  head: gitRef,
});
const event = z.object({
  number: z.int().positive(),
  installation: repository.optional(),
  action: z.enum(["opened", "reopened", "synchronize", "ready_for_review"]),
  repository: repository.extend({ full_name: z.string() }),
  pull_request: pullRequest,
});
const current = pullRequest.extend({ number: z.int().positive() });

export type Revision = { number: number; head: string; base: string };
type Repository = Pick<Env, "REPOSITORY" | "REPOSITORY_ID">;

function sameRepository(
  pr: z.infer<typeof pullRequest>,
  env: Repository,
): boolean {
  return (
    String(pr.base.repo.id) === env.REPOSITORY_ID &&
    pr.head.repo.id === pr.base.repo.id
  );
}

export function parseRevision(
  payload: unknown,
  env: Bindings,
): Revision | undefined {
  const result = event.safeParse(payload);
  if (!result.success) return;
  const { number, repository, pull_request: pr } = result.data;
  if (
    (env.INSTALLATION_ID &&
      String(result.data.installation?.id) !== env.INSTALLATION_ID) ||
    String(repository.id) !== env.REPOSITORY_ID ||
    repository.full_name !== env.REPOSITORY ||
    !sameRepository(pr, env)
  )
    return;
  return { number, head: pr.head.sha, base: pr.base.sha };
}

const mainRef = z.object({
  ref: z.literal("refs/heads/main"),
  object: z.object({ type: z.literal("commit"), sha: gitRef.shape.sha }),
});

export type CheckedRevision =
  (Revision & { tip: string }) | "stale" | "rate-limited" | "unavailable";

export async function checkRevision(
  env: Bindings,
  expected: { number: number; head?: string },
): Promise<CheckedRevision> {
  const { pull, branch } = await readRevision(env, expected.number);
  if (pull.status === 404) return "stale";
  for (const response of [pull, branch]) {
    if (!response.ok)
      return response.headers.get("x-ratelimit-remaining") === "0"
        ? "rate-limited"
        : "unavailable";
  }
  const result = current.safeParse(await pull.json());
  if (!result.success) return "stale";
  const pr = result.data;
  if (
    !sameRepository(pr, env) ||
    pr.number !== expected.number ||
    (expected.head !== undefined && pr.head.sha !== expected.head)
  )
    return "stale";
  return {
    number: pr.number,
    head: pr.head.sha,
    base: pr.base.sha,
    tip: mainRef.parse(await branch.json()).object.sha,
  };
}
