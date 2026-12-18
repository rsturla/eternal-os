import { z } from "zod";
import { digest, positiveInteger, requireState, sha } from "./evidence.ts";
import { safeBranch, safeRepository } from "./git-contract.ts";
import type { Change } from "./one-change.ts";

const REQUEST_TIMEOUT_MS = 10_000;
const ZERO_SHA = "0".repeat(40);
const commitSha = sha.refine((value) => value !== ZERO_SHA);

export type PullRequestEnv = {
  GITHUB_REPOSITORY: string;
  GITHUB_REPOSITORY_ID: string;
  GITHUB_BRANCH: string;
  GITHUB_READ_TOKEN: string;
  POLICY: string;
};

const repository = z.object({
  id: positiveInteger,
  full_name: z.string(),
});

const pullRequest = z.object({
  number: positiveInteger,
  state: z.enum(["open", "closed"]),
  draft: z.boolean(),
  commits: z.int().nonnegative(),
  base: z.object({
    ref: z.string(),
    sha: commitSha,
    repo: repository,
  }),
  head: z.object({
    sha: commitSha,
    repo: repository.nullable(),
  }),
});

export class RetryableRead extends Error {}

export function validateTarget(env: PullRequestEnv) {
  requireState(
    typeof env.GITHUB_REPOSITORY === "string" &&
      safeRepository(env.GITHUB_REPOSITORY),
    "unsafe GitHub repository",
  );
  const repositoryId = Number(env.GITHUB_REPOSITORY_ID);
  requireState(
    /^[1-9][0-9]*$/.test(env.GITHUB_REPOSITORY_ID) &&
      Number.isSafeInteger(repositoryId) &&
      repositoryId > 0,
    "invalid repository ID",
  );
  requireState(
    typeof env.GITHUB_BRANCH === "string" && safeBranch(env.GITHUB_BRANCH),
    "unsafe branch name",
  );
  requireState(
    typeof env.GITHUB_READ_TOKEN === "string" &&
      env.GITHUB_READ_TOKEN.length > 0 &&
      !/\s/.test(env.GITHUB_READ_TOKEN),
    "invalid read token",
  );
  requireState(digest.safeParse(env.POLICY).success, "invalid policy digest");
  return repositoryId;
}

// This is an advisory preview only: GitHub pull-request metadata does not
// prove commit ancestry and is not approval evidence.
export async function readChange(
  env: PullRequestEnv,
  pr: number,
  request: typeof fetch = fetch,
): Promise<Change | null> {
  const repositoryId = validateTarget(env);
  requireState(
    Number.isSafeInteger(pr) && pr > 0,
    "invalid pull-request number",
  );

  let response: Response;
  try {
    response = await request(
      `https://api.github.com/repos/${env.GITHUB_REPOSITORY}/pulls/${pr}`,
      {
        method: "GET",
        headers: {
          Authorization: `Bearer ${env.GITHUB_READ_TOKEN}`,
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": "2022-11-28",
          "User-Agent": "eternal-os-pipeline",
        },
        redirect: "manual",
        signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
      },
    );
  } catch {
    throw new RetryableRead("GitHub read interrupted");
  }
  if (response.status >= 500 || response.status === 408)
    throw new RetryableRead("GitHub temporarily unavailable");
  requireState(
    response.ok,
    `pull request unavailable with status ${response.status}`,
  );

  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    throw new Error("malformed pull request response");
  }
  const parsed = pullRequest.safeParse(payload);
  if (!parsed.success) throw new Error("malformed pull request response");
  const current = parsed.data;

  requireState(current.number === pr, "pull request response number mismatch");
  requireState(
    current.base.repo.id === repositoryId &&
      current.base.repo.full_name === env.GITHUB_REPOSITORY,
    "pull request target mismatch",
  );

  if (
    previewExclusion({
      open: current.state === "open",
      draft: current.draft,
      target: current.base.ref === env.GITHUB_BRANCH,
      sameRepo: current.head.repo?.id === current.base.repo.id,
      parent: current.base.sha,
      head: current.head.sha,
      commits: current.commits,
    })
  )
    return null;

  return {
    pr: current.number,
    head: current.head.sha,
    parent: current.base.sha,
    policy: env.POLICY,
  };
}

export function previewExclusion(pr: {
  open: boolean;
  draft: boolean;
  target: boolean;
  sameRepo: boolean;
  parent: string;
  head: string;
  commits: number;
}) {
  if (!pr.open || !pr.target) return "wrong-target";
  if (pr.draft) return "draft";
  if (!pr.sameRepo) return "fork-or-deleted";
  if (pr.parent === pr.head) return "empty";
  if (pr.commits !== 1) return "commit-count";
  return null;
}
