import { z } from "zod";
import { positiveInteger, sha } from "./evidence.ts";

export const rpmRepository = "R_kgDOVmYo0w";
export const rpmCheck = {
  name: "RPM transaction",
  appId: 15368,
  evidence: "rpm-workflow",
} as const;
const jobs = {
  plan: "Plan RPM transaction / Resolve dependency closure",
  start: "Start RPM transaction / Dispatch verified plan",
  publish: "RPM wave / Export accepted transaction",
  failure: "RPM wave / Report transaction failure",
};

// Wave jobs can be absent from the PR rollup. Query their suite on the
// frozen commit, using only static aliases and check names.
const jobFields = Object.entries(jobs)
  .map(
    ([alias, name]) => `
  ${alias}: checkRuns(first:2,filterBy:{checkName:"${name}",checkType:ALL}) {
    pageInfo { hasNextPage }
    nodes {
      name status conclusion
      steps(first:24) { pageInfo { hasNextPage } nodes { name status conclusion } }
    }
  }`,
  )
  .join("\n");
export const rpmFields = `commits(last:1) { nodes { commit {
  statusCheckRollup { contexts(first:100) { nodes { ... on StatusContext {
    creator { __typename ... on Bot { id } } targetUrl description
  } } } }
  checkSuites(last:16,filterBy:{appId:15368}) {
    pageInfo { hasPreviousPage }
    nodes {
      matchingPullRequests(first:2) { pageInfo { hasNextPage } nodes { number } }
      app { databaseId } status conclusion commit { oid }
      workflowRun { databaseId runAttempt event workflow { databaseId } }
      ${jobFields}
    }
  }
} } }`;
const status = z.object({
  creator: z.object({
    __typename: z.literal("Bot"),
    id: z.literal("MDM6Qm90NDE4OTgyODI="),
  }),
  targetUrl: z.string(),
  description: z.string(),
  state: z.string(),
});
const complete = z.object({ hasNextPage: z.literal(false) });
const step = z.object({
  name: z.string(),
  status: z.literal("COMPLETED"),
  conclusion: z.string(),
});
const single = z.object({
  pageInfo: complete,
  nodes: z.tuple([
    step.extend({
      steps: z.object({ pageInfo: complete, nodes: z.array(step) }),
    }),
  ]),
});
const suites = z.object({
  pageInfo: z.object({ hasPreviousPage: z.literal(false) }),
  nodes: z.array(
    z
      .object({
        matchingPullRequests: z.unknown(),
        app: z.object({ databaseId: z.literal(15368) }),
        commit: z.object({ oid: sha }),
        status: z.string(),
        conclusion: z.string().nullable(),
        workflowRun: z.object({
          databaseId: positiveInteger,
          runAttempt: positiveInteger,
          event: z.string(),
          workflow: z.object({ databaseId: positiveInteger }),
        }),
      })
      .loose(),
  ),
});
export function rpmVerdict(
  head: string,
  raw: unknown,
  contexts: unknown[],
  pr: number | undefined,
  pinnedRun?: number,
  confirmingMerged = false,
): "approved" | "rejected" | "unavailable" {
  const items = contexts.filter((c) => {
    const item = c as { __typename?: string; context?: string; name?: string };
    return item?.context === rpmCheck.name || item?.name === rpmCheck.name;
  });
  const classic = status
    .extend({ __typename: z.literal("StatusContext") })
    .safeParse(items[0]);
  const parsed = suites.safeParse(raw);
  if (items.length !== 1 || !classic.success || !parsed.success)
    return "unavailable";
  const ci = parsed.data.nodes.filter(
    (s) => s.workflowRun.workflow.databaseId === 410486119,
  );
  const matches = ci.filter(
    (s) =>
      classic.data.targetUrl ===
      "https://github.com/rsturla/eternal-os/actions/runs/" +
        s.workflowRun.databaseId,
  );
  const run = matches[0];
  if (
    !run ||
    matches.length !== 1 ||
    run.commit.oid !== head ||
    (pinnedRun !== undefined && run.workflowRun.databaseId !== pinnedRun) ||
    run.workflowRun.runAttempt !== 1 ||
    run.status !== "COMPLETED" ||
    ci.some(
      (s) =>
        s.workflowRun.databaseId > run.workflowRun.databaseId ||
        s.status !== "COMPLETED",
    )
  )
    return "unavailable";
  const associated = z
    .object({
      pageInfo: complete,
      nodes: z.array(z.object({ number: positiveInteger })).max(1),
    })
    .safeParse(run.matchingPullRequests);
  if (!associated.success || pr === undefined) return "unavailable";
  // GitHub can drop the PR association after merge. Only the exact run
  // bound to the signed head and checked before dispatch may survive this.
  if (associated.data.nodes.length === 0) {
    if (!confirmingMerged || pinnedRun === undefined) return "unavailable";
  } else if (associated.data.nodes[0]!.number !== pr) return "unavailable";
  const job = (key: keyof typeof jobs, expected: Record<string, string>) => {
    const parsedJob = single.safeParse(run[key]);
    if (!parsedJob.success) return false;
    const check = parsedJob.data.nodes[0];
    return (
      check.name === jobs[key] &&
      check.conclusion === "SUCCESS" &&
      Object.entries(expected).every(([name, outcome]) => {
        const found = check.steps.nodes.filter((s) => s.name === name);
        return found.length === 1 && found[0]?.conclusion === outcome;
      })
    );
  };
  const { event } = run.workflowRun;
  if (
    classic.data.state === "FAILURE" &&
    run.conclusion === "FAILURE" &&
    event === "workflow_dispatch" &&
    job("failure", { "Fail the transaction status": "SUCCESS" })
  )
    return "rejected";
  if (classic.data.state !== "SUCCESS" || run.conclusion !== "SUCCESS")
    return "unavailable";
  if (
    event === "workflow_dispatch" &&
    classic.data.description === "RPM closure and acceptance passed" &&
    job("publish", {
      "Export verified source and accepted artifacts": "SUCCESS",
      "Pass the transaction status": "SUCCESS",
    })
  )
    return "approved";
  if (
    event === "pull_request" &&
    classic.data.description === "No RPM changes" &&
    job("plan", {
      "Check for an empty RPM selection": "SUCCESS",
      "Restore previous candidates": "SKIPPED",
      "Plan dependency closure": "SKIPPED",
      "Upload transaction checkpoint": "SKIPPED",
    }) &&
    job("start", {
      "Confirm empty or previously accepted transaction": "SUCCESS",
      "Download the planned transaction": "SKIPPED",
      "Dispatch first dependency wave": "SKIPPED",
    })
  )
    return "approved";
  return "unavailable";
}
