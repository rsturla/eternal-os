import { rpmCheck, rpmRepository } from "./rpm-workflow.ts";
import { dispatcher, emptyEvidence } from "./shadow-empty.ts";
import { z } from "zod";
import {
  approvalFields,
  buildQuery,
  checkVerdict,
  reviewVerdict,
  productionChecks,
  type PullRequest,
  type RequiredCheck,
} from "./approvals.ts";
import { previewExclusion } from "./pull-request.ts";
import { positiveInteger, sha, requireState } from "./evidence.ts";

const repositoryId = rpmRepository;
const branch = "main";
const query = `query Shadow($after:String) {
 repository(owner:"rsturla",name:"eternal-os"){
  id
  pullRequests(states:OPEN,baseRefName:"main",first:20,after:$after,orderBy:{field:CREATED_AT,direction:ASC}){
    pageInfo{hasNextPage endCursor}
    nodes{ number baseRefOid headRepository{id}
      commits(last:1){ totalCount nodes{commit{parents(first:2){nodes{oid}} statusCheckRollup{
        state contexts(first:100){nodes{... on StatusContext{
          creator{__typename ... on Bot{id}} targetUrl description
        }}}
      }}} }
      ${approvalFields}
    }
  }
 }
}`;
const check = z.object({ context: z.string().min(1), app_id: positiveInteger });
const page = z.object({
  errors: z.array(z.unknown()).max(0).optional(),
  data: z.object({
    repository: z.object({
      id: z.literal(repositoryId),
      pullRequests: z.object({
        pageInfo: z.object({
          hasNextPage: z.boolean(),
          endCursor: z.string().nullable(),
        }),
        nodes: z.array(
          z
            .object({
              number: positiveInteger,
              baseRefOid: sha,
              headRefOid: sha,
              baseRefName: z.literal(branch),
              state: z.literal("OPEN"),
              isDraft: z.boolean(),
              headRepository: z.object({ id: z.string() }).nullable(),
              commits: z.object({
                totalCount: z.int().nonnegative(),
                nodes: z
                  .array(
                    z.object({
                      commit: z
                        .object({
                          oid: sha,
                          parents: z.object({
                            nodes: z.array(z.object({ oid: sha })).max(2),
                          }),
                          statusCheckRollup: z
                            .object({ state: z.string() })
                            .loose()
                            .nullable(),
                        })
                        .loose(),
                    }),
                  )
                  .length(1),
              }),
            })
            .loose(),
        ),
      }),
    }),
  }),
});
type Page = z.infer<typeof page>["data"]["repository"]["pullRequests"];
// Diagnostic only. The bot and a link to an Actions run cannot authenticate
// the app behind a classic status or identify which job posted it.
const contexts = z.object({
  pageInfo: z.object({ hasNextPage: z.literal(false) }),
  nodes: z.array(
    z
      .object({ __typename: z.string(), context: z.string().optional() })
      .loose(),
  ),
});
const rpmStatus = z.object({
  state: z.enum(["SUCCESS", "FAILURE", "ERROR", "PENDING", "EXPECTED"]),
  description: z.string().nullish(),
  creator: z.object({
    __typename: z.literal("Bot"),
    id: z.literal("MDM6Qm90NDE4OTgyODI="),
  }),
  targetUrl: z
    .string()
    .regex(
      /^https:\/\/github\.com\/rsturla\/eternal-os\/actions\/runs\/[1-9][0-9]{0,15}$/,
    ),
});
const workflow = z.object({
  id: positiveInteger,
  repository: z.object({ node_id: z.literal(repositoryId) }),
  head_sha: sha,
  pull_requests: z.unknown().optional(),
  workflow_id: z.literal(410486119),
  check_suite_id: positiveInteger,
  run_attempt: positiveInteger,
  path: z.literal(".github/workflows/ci.yml"),
  event: z.enum(["pull_request", "workflow_dispatch"]),
  status: z.string(),
  conclusion: z.string().nullable(),
});

const suitePage = z.object({
  total_count: z.int().nonnegative(),
  check_runs: z
    .array(
      z.object({
        id: positiveInteger,
        name: z.string(),
        head_sha: sha,
        check_suite: z.object({ id: positiveInteger }),
        app: z.object({ id: positiveInteger }),
        status: z.string(),
        conclusion: z.string().nullable(),
        details_url: z.string().nullable(),
      }),
    )
    .max(100),
});

// A successful dispatch can start asynchronous work. Only the export job
// witnesses acceptance. A successful failure reporter witnesses a failure.
async function jobEvidence(
  target: Pick<ReturnType<typeof observe>, "pr" | "base" | "head">,
  status: z.infer<typeof rpmStatus>,
  run: z.infer<typeof workflow>,
  read: (path: string) => Promise<unknown>,
) {
  if (run.run_attempt !== 1 || run.status !== "completed") return "incomplete";
  const page = suitePage.safeParse(
    await read(
      "repos/rsturla/eternal-os/check-suites/" +
        run.check_suite_id +
        "/check-runs?filter=all&per_page=100",
    ),
  );
  if (!page.success || page.data.total_count !== page.data.check_runs.length)
    return "incomplete";
  const jobs = page.data.check_runs;
  if (
    !jobs.every(
      (j) =>
        j.head_sha === run.head_sha &&
        j.check_suite.id === run.check_suite_id &&
        j.app.id === 15368 &&
        j.details_url === status.targetUrl + "/job/" + j.id &&
        j.status === "completed",
    )
  )
    return "mismatch";
  function outcome(name: string) {
    const matches = jobs.filter((j) => j.name === name);
    return matches.length === 1 ? matches[0]!.conclusion : null;
  }
  const exported = outcome("RPM wave / Export accepted transaction");
  const failed = outcome("RPM wave / Report transaction failure");
  if (run.event === "workflow_dispatch") {
    if (
      status.state === "SUCCESS" &&
      status.description === "RPM closure and acceptance passed" &&
      run.conclusion === "success" &&
      exported === "success" &&
      failed === "skipped"
    )
      return "exported";
    if (
      status.state === "FAILURE" &&
      run.conclusion === "failure" &&
      failed === "success" &&
      exported !== "success"
    )
      return "failure-reported";
  }
  if (
    run.event === "pull_request" &&
    status.state === "SUCCESS" &&
    status.description === "No RPM changes" &&
    run.conclusion === "success" &&
    outcome(dispatcher) === "success"
  )
    return emptyEvidence(target, run.id, run.pull_requests, jobs, read);
  return "inconclusive";
}

async function correlate(
  raw: unknown,
  target: Pick<ReturnType<typeof observe>, "pr" | "base" | "head">,
  read: (path: string) => Promise<unknown>,
) {
  const parsed = contexts.safeParse(raw);
  if (!parsed.success) return { source: "incomplete" };
  const matches = parsed.data.nodes.filter(
    (n) => n.__typename === "StatusContext" && n.context === "RPM transaction",
  );
  if (matches.length !== 1)
    return { source: matches.length ? "ambiguous" : "absent" };
  const status = rpmStatus.safeParse(matches[0]);
  if (!status.success) return { source: "unrecognized" };
  const run = Number(status.data.targetUrl.split("/").at(-1));
  if (!Number.isSafeInteger(run)) return { source: "unrecognized" };
  const info = { run, state: status.data.state };
  const result = workflow.safeParse(
    await read("repos/rsturla/eternal-os/actions/runs/" + run),
  );
  if (
    !result.success ||
    result.data.id !== run ||
    result.data.head_sha !== target.head
  )
    return { ...info, source: "mismatch" };
  const { event, status: phase, conclusion } = result.data;
  const job = await jobEvidence(target, status.data, result.data, read);
  return { ...info, source: "correlated", event, phase, conclusion, job };
}

function observe(
  pr: Page["nodes"][number],
  required: RequiredCheck[],
  main: string,
) {
  const head = pr.headRefOid;
  const commit = pr.commits.nodes[0]!.commit;
  requireState(commit.oid === head, "head changed during observation");
  const exclusion = previewExclusion({
    open: true,
    target: true,
    draft: pr.isDraft,
    sameRepo: pr.headRepository?.id === repositoryId,
    parent: pr.baseRefOid,
    head,
    commits: pr.commits.totalCount,
  });
  const parents = commit.parents.nodes;
  const preparation =
    pr.baseRefOid !== main
      ? "stale-base"
      : parents.length === 1 && parents[0]?.oid === main
        ? "direct-child"
        : "needs-preparation";
  const evidence = pr as PullRequest;
  const review = reviewVerdict(
    "admission",
    branch,
    head,
    evidence,
    productionChecks(required) ? 0 : 1,
  );
  const checks = checkVerdict(required, head, evidence);
  return {
    pr: pr.number,
    head,
    base: pr.baseRefOid,
    preparation,
    exclusion,
    ci: commit.statusCheckRollup?.state ?? "NONE",
    review,
    checks,
    classicStatuses: required
      .filter((c) =>
        evidence.commits?.nodes?.[0]?.commit?.statusCheckRollup?.contexts?.nodes?.some(
          (n) => n.__typename === "StatusContext" && n.context === c.name,
        ),
      )
      .map((c) => c.name),
    missingEvidence: required
      .filter((c) => checkVerdict([c], head, evidence) === "unavailable")
      .map((c) => c.name),
    wouldPass:
      !exclusion &&
      preparation === "direct-child" &&
      checks === "approved" &&
      review === "approved",
  };
}

// No arbitrary endpoint, PR checkout, mutation or queue binding.
export async function sample(token: string, request: typeof fetch = fetch) {
  async function get(path: string, body?: string) {
    const r = await request("https://api.github.com/" + path, {
      method: body ? "POST" : "GET",
      ...(body ? { body } : {}),
      headers: {
        Authorization: "Bearer " + token,
        "User-Agent": "eternal-read-only-trial",
        "Content-Type": "application/json",
      },
      redirect: "manual",
      signal: AbortSignal.timeout(15000),
    });
    requireState(r.ok, "GitHub read failed: " + r.status);
    if (path.includes("/commits/") && r.headers.has("link")) return null;
    return r.json();
  }
  const protection = z
    .object({
      protected: z.literal(true),
      commit: z.object({ sha }),
      protection: z.object({
        required_status_checks: z.object({ checks: z.array(check).min(1) }),
      }),
    })
    .parse(await get("repos/rsturla/eternal-os/branches/main"));
  const required = protection.protection.required_status_checks.checks.map(
    (c) => ({ name: c.context, appId: c.app_id }),
  );
  const rows = new Map<
    number,
    ReturnType<typeof observe> & {
      workflowChecks?: ReturnType<typeof checkVerdict>;
      workflowReadMs?: number;
      rpmTransaction?: Awaited<ReturnType<typeof correlate>>;
    }
  >();
  let remainingReads = 40;
  let after: string | null = null;
  for (let i = 0; i < 10; i++) {
    const result: Page = page.parse(
      await get("graphql", JSON.stringify({ query, variables: { after } })),
    ).data.repository.pullRequests;
    for (const pr of result.nodes) {
      requireState(!rows.has(pr.number), "duplicate PR during pagination");
      const row = observe(pr, required, protection.commit.sha);
      if (row.exclusion) rows.set(pr.number, row);
      else {
        const rpmTransaction = await correlate(
          pr.commits.nodes[0]!.commit.statusCheckRollup?.contexts,
          row,
          (path) => {
            requireState(
              remainingReads-- > 0,
              "trial workflow read limit exceeded",
            );
            return get(path);
          },
        );
        // Exercise the one-PR admission query separately. Expanding all
        // suites for a page of unrelated PRs can exceed GitHub's timeout.
        if (
          rpmTransaction.source === "correlated" &&
          "run" in rpmTransaction &&
          required.some(
            (c) => c.name === rpmCheck.name && c.appId === rpmCheck.appId,
          )
        ) {
          requireState(
            remainingReads-- > 0,
            "trial workflow read limit exceeded",
          );
          const start = Date.now();
          const reply = (await get(
            "graphql",
            JSON.stringify({
              query: buildQuery(1, true),
              variables: { owner: "rsturla", name: "eternal-os", p0: row.pr },
            }),
          )) as {
            errors?: unknown[];
            data?: { repository?: { id: string; p0?: PullRequest } };
          };
          const repository = reply.data?.repository;
          requireState(
            !reply.errors?.length &&
              repository?.id === repositoryId &&
              repository.p0?.headRefOid === row.head,
            "workflow sample changed",
          );
          const workflowChecks = checkVerdict(
            required.map((c) =>
              c.name === rpmCheck.name && c.appId === rpmCheck.appId
                ? rpmCheck
                : c,
            ),
            row.head,
            repository.p0,
            row.pr,
            rpmTransaction.run,
          );
          rows.set(pr.number, {
            ...row,
            rpmTransaction,
            workflowChecks,
            workflowReadMs: Date.now() - start,
          });
        } else rows.set(pr.number, { ...row, rpmTransaction });
      }
    }
    if (!result.pageInfo.hasNextPage)
      return {
        at: new Date().toISOString(),
        main: protection.commit.sha,
        required,
        rows: [...rows.values()],
      };
    after = result.pageInfo.endCursor;
    requireState(after, "missing page cursor");
  }
  throw new Error("trial page limit exceeded");
}
