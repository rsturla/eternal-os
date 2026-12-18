import { z } from "zod";
import { positiveInteger, sha } from "./evidence.ts";

const planner = "Plan RPM transaction / Resolve dependency closure";
export const dispatcher = "Start RPM transaction / Dispatch verified plan";
const repo = z.object({ id: z.literal(1449535699) });
const ref = z.object({ repo, sha });
const association = z.tuple([
  z.object({
    number: positiveInteger,
    head: ref,
    base: ref.extend({ ref: z.literal("main") }),
  }),
]);
const steps = z.array(
  z.object({ name: z.string(), conclusion: z.string().nullable() }),
);
const jobs = z.object({
  total_count: positiveInteger,
  jobs: z
    .array(
      z.object({
        id: positiveInteger,
        name: z.string(),
        run_id: positiveInteger,
        run_attempt: z.literal(1),
        head_sha: sha,
        status: z.string(),
        conclusion: z.string().nullable(),
        steps: steps.nullish(),
      }),
    )
    .max(100),
});
const commit = z.object({
  sha,
  parents: z.tuple([z.object({ sha })]),
  files: z
    .array(
      z.object({
        filename: z.string(),
        status: z.enum(["added", "removed", "modified"]),
      }),
    )
    .min(1)
    .max(99),
});
type Target = { pr: number; head: string; base: string };
type Check = { id: number; name: string; conclusion: string | null };

// The confirmation step also runs for reused transactions. Require the
// planner's empty-selection path and independently restrict the diff.
export async function emptyEvidence(
  target: Target,
  run: number,
  pulls: unknown,
  checks: Check[],
  read: (path: string) => Promise<unknown>,
) {
  const linked = association.safeParse(pulls);
  if (!linked.success) return "dispatch-only";
  const [pr] = linked.data;
  if (
    pr.number !== target.pr ||
    pr.head.sha !== target.head ||
    pr.base.sha !== target.base
  )
    return "mismatch";
  const page = jobs.safeParse(
    await read(
      `repos/rsturla/eternal-os/actions/runs/${run}/attempts/1/jobs?per_page=100`,
    ),
  );
  if (!page.success || page.data.total_count !== page.data.jobs.length)
    return "incomplete";
  const runJobs = page.data.jobs;
  function observed(name: string, expected: Record<string, string>) {
    const owned = checks.filter((c) => c.name === name);
    const candidates = runJobs.filter((j) => j.name === name);
    const job = candidates[0];
    if (
      owned.length !== 1 ||
      owned[0]?.conclusion !== "success" ||
      candidates.length !== 1 ||
      !job ||
      job.id !== owned[0].id ||
      job.run_id !== run ||
      job.head_sha !== target.head ||
      job.status !== "completed" ||
      job.conclusion !== "success"
    )
      return false;
    return Object.entries(expected).every(([step, conclusion]) => {
      const matches = job.steps?.filter((s) => s.name === step);
      return matches?.length === 1 && matches[0]?.conclusion === conclusion;
    });
  }
  if (
    !observed(planner, {
      "Check for an empty RPM selection": "success",
      "Restore previous candidates": "skipped",
      "Plan dependency closure": "skipped",
      "Upload transaction checkpoint": "skipped",
    }) ||
    !observed(dispatcher, {
      "Confirm empty or previously accepted transaction": "success",
      "Download the planned transaction": "skipped",
      "Dispatch first dependency wave": "skipped",
    })
  )
    return "dispatch-only";
  const diff = commit.safeParse(
    await read(`repos/rsturla/eternal-os/commits/${target.head}?per_page=100`),
  );
  if (
    !diff.success ||
    diff.data.sha !== target.head ||
    diff.data.parents[0].sha !== target.base
  )
    return "incomplete";
  return diff.data.files.every(
    (f) =>
      f.filename === "README.md" ||
      /^docs\/[A-Za-z0-9_-]+\.md$/.test(f.filename),
  )
    ? "empty-docs"
    : "empty-preflight";
}
