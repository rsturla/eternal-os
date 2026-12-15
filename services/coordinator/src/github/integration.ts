import { z } from "zod";
import { type IntegrationLedger } from "../integration/ledger";

const sha = z.string().regex(/^[a-f0-9]{40}$/);
const repository = z.object({ id: z.int().positive() });
const pull = z.object({
  merged: z.literal(true),
  state: z.literal("closed"),
  number: z.int().positive(),
  commits: z.int().positive(),
  merge_commit_sha: sha,
  head: z.object({ sha, repo: repository }),
  base: z.object({ ref: z.literal("main"), repo: repository }),
});
const commit = z.object({
  sha,
  parents: z.array(z.object({ sha })).length(1),
  commit: z.object({ tree: z.object({ sha }) }),
});
const comparison = z.object({
  status: z.literal("ahead"),
  behind_by: z.literal(0),
  ahead_by: z.int().positive(),
  base_commit: z.object({ sha }),
  merge_base_commit: z.object({ sha }),
  total_commits: z.int().positive(),
  commits: z.array(commit).min(1),
});

// Accept only repository API responses read by a trusted caller. The webhook
// is a wake-up signal. A rebase can contain multiple linear commits. Consume
// just the next PR so that later admissions must verify their own parent.
export function reconcileMerge(
  ledger: IntegrationLedger,
  expected: { intent: string; parent: string; tip: string },
  mergedPull: unknown,
  mainComparison: unknown,
) {
  const pr = pull.parse(mergedPull);
  const range = comparison.parse(mainComparison);
  if (
    String(pr.head.repo.id) !== ledger.repository ||
    pr.head.repo.id !== pr.base.repo.id
  )
    throw new Error("Foreign pull request");
  if (
    range.base_commit.sha !== expected.parent ||
    range.merge_base_commit.sha !== expected.parent ||
    range.ahead_by !== range.total_commits ||
    range.total_commits !== range.commits.length ||
    range.commits.at(-1)?.sha !== expected.tip
  )
    throw new Error("Incomplete main history");
  let parent = expected.parent;
  const seen = new Set([parent]);
  for (const item of range.commits) {
    if (item.parents[0]?.sha !== parent || seen.has(item.sha))
      throw new Error("Nonlinear main history");
    seen.add(item.sha);
    parent = item.sha;
  }
  const last = range.commits[pr.commits - 1];
  if (!last || last.sha !== pr.merge_commit_sha)
    throw new Error("Unexpected merged commit");
  return ledger.confirm({
    intent: expected.intent,
    pr: String(pr.number),
    head: pr.head.sha,
    parent: expected.parent,
    tree: last.commit.tree.sha,
    commit: last.sha,
  });
}
