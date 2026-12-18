import { rpmCheck } from "./rpm-workflow.ts";
import { positiveInteger, sha } from "./evidence.ts";
import { productionChecks, type Approvals } from "./approvals.ts";
import { z } from "zod";

const protection = z.object({
  enforce_admins: z.object({ enabled: z.boolean() }),
  allow_deletions: z.object({ enabled: z.boolean() }),
  allow_force_pushes: z.object({ enabled: z.boolean() }),
  required_pull_request_reviews: z
    .object({
      required_approving_review_count: z.int().nonnegative(),
      dismiss_stale_reviews: z.boolean(),
      require_code_owner_reviews: z.boolean(),
    })
    .nullish(),
  restrictions: z
    .object({
      users: z.array(z.unknown()),
      teams: z.array(z.unknown()),
      apps: z.array(z.object({ slug: z.string() })),
    })
    .nullish(),
  required_status_checks: z
    .object({
      checks: z.array(
        z.object({ context: z.string(), app_id: z.int().nullable() }),
      ),
    })
    .nullish(),
});
const run = z.object({
  name: z.string(),
  app: z.object({ id: z.int() }).nullable(),
});

// REST identifies the sample only. The writer's independent GraphQL
// confirmation must verify the workflow, its jobs and the exact PR head.
export function productionSample(
  commit: string,
  pulls: unknown,
  statuses: unknown,
) {
  const head = sha.parse(commit);
  const matches = z
    .array(
      z.object({
        number: positiveInteger,
        head: z.object({ sha }),
        base: z.object({ ref: z.string() }),
      }),
    )
    .parse(pulls)
    .filter((p) => p.head.sha === head && p.base.ref === "main");
  if (matches.length !== 1) return null;
  const status = z
    .array(z.object({ context: z.string(), target_url: z.string().nullish() }))
    .parse(statuses)
    .find((s) => s.context === rpmCheck.name);
  const id = status?.target_url?.match(
    /^https:\/\/github\.com\/rsturla\/eternal-os\/actions\/runs\/([1-9][0-9]*)$/,
  )?.[1];
  const run = positiveInteger.safeParse(Number(id));
  return run.success
    ? { pr: matches[0]!.number, head, rpmRun: run.data }
    : null;
}

// Advisory only. Report gaps in classic protection and evidence shape.
// Never infer that rulesets or a successful audit grant write authority.
export function branchAudit(
  input: unknown,
  rules: unknown,
  runs: unknown,
  writer: string,
  zeroApprovals = false,
  productionEvidence?: Approvals,
) {
  const active = z.array(z.object({ type: z.string() })).parse(rules);
  const sample = z.array(run).parse(runs);
  const gaps: string[] = [];
  if (active.some((rule) => rule.type === "merge_queue"))
    gaps.push("GitHub merge queue active");
  if (active.some((rule) => rule.type !== "merge_queue"))
    gaps.push("additional rulesets need manual review");
  if (input === null) return [...gaps, "no classic branch protection"];
  const policy = protection.parse(input);
  if (!policy.enforce_admins.enabled) gaps.push("administrators exempt");
  if (policy.allow_deletions.enabled) gaps.push("branch deletion allowed");
  if (policy.allow_force_pushes.enabled) gaps.push("force pushes allowed");
  const review = policy.required_pull_request_reviews;
  if (zeroApprovals) {
    if (
      review?.required_approving_review_count !== 0 ||
      review.require_code_owner_reviews
    )
      gaps.push("production approval policy changed");
    if (
      !productionChecks(
        (policy.required_status_checks?.checks ?? []).map((c) => ({
          name: c.context,
          appId: c.app_id,
        })),
      )
    )
      gaps.push("missing production checks");
  } else if (!review?.required_approving_review_count)
    gaps.push("no required approval");
  if (!review?.dismiss_stale_reviews) gaps.push("stale reviews retained");
  if (!zeroApprovals && !review?.require_code_owner_reviews)
    gaps.push("owner review optional");
  const allowed = policy.restrictions;
  if (
    !allowed ||
    allowed.users.length ||
    allowed.teams.length ||
    allowed.apps.length !== 1 ||
    allowed.apps[0]?.slug !== writer
  )
    gaps.push("pushes not restricted to the configured writer");
  const checks = policy.required_status_checks?.checks;
  if (!checks?.length) gaps.push("no required checks");
  for (const { context, app_id } of checks ?? []) {
    if (!app_id || app_id < 1)
      gaps.push("check lacks an app binding: " + context);
    else if (
      zeroApprovals &&
      context === rpmCheck.name &&
      app_id === rpmCheck.appId
    ) {
      if (productionEvidence !== "approved")
        gaps.push("production workflow evidence not verified");
    } else if (
      !sample.some((item) => item.name === context && item.app?.id === app_id)
    )
      gaps.push("no matching app-owned check run on sample: " + context);
  }
  return gaps;
}
