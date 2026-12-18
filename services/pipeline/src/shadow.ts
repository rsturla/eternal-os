import { z } from "zod";
import {
  approvalFields,
  checkVerdict,
  reviewVerdict,
  type PullRequest,
  type RequiredCheck,
} from "./approvals.ts";
import { previewExclusion } from "./pull-request.ts";
import { positiveInteger, sha, requireState } from "./evidence.ts";

const repositoryId = "R_kgDOVmYo0w";
const branch = "main";
const query = `query Shadow($after:String) {
 repository(owner:"rsturla",name:"eternal-os"){
  id
  pullRequests(states:OPEN,baseRefName:"main",first:20,after:$after,orderBy:{field:CREATED_AT,direction:ASC}){
    pageInfo{hasNextPage endCursor}
    nodes{ number baseRefOid headRepository{id}
      commits(last:1){ totalCount nodes{commit{statusCheckRollup{
        state contexts(first:100){nodes{... on StatusContext{
          creator{__typename ... on Bot{id}} targetUrl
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
  path: z.literal(".github/workflows/ci.yml"),
  event: z.enum(["pull_request", "workflow_dispatch"]),
  status: z.string(),
  conclusion: z.string().nullable(),
});

async function correlate(
  raw: unknown,
  head: string,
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
    result.data.head_sha !== head
  )
    return { ...info, source: "mismatch" };
  const { event, status: phase, conclusion } = result.data;
  return { ...info, source: "correlated", event, phase, conclusion };
}

function observe(pr: Page["nodes"][number], required: RequiredCheck[]) {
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
  const evidence = pr as PullRequest;
  const review = reviewVerdict("admission", branch, head, evidence);
  const checks = checkVerdict(required, head, evidence);
  return {
    pr: pr.number,
    head,
    base: pr.baseRefOid,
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
    wouldPass: !exclusion && checks === "approved" && review === "approved",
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
    return r.json();
  }
  const protection = z
    .object({
      protected: z.literal(true),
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
      rpmTransaction?: Awaited<ReturnType<typeof correlate>>;
    }
  >();
  let remainingRuns = 20;
  let after: string | null = null;
  for (let i = 0; i < 10; i++) {
    const result: Page = page.parse(
      await get("graphql", JSON.stringify({ query, variables: { after } })),
    ).data.repository.pullRequests;
    for (const pr of result.nodes) {
      requireState(!rows.has(pr.number), "duplicate PR during pagination");
      const row = observe(pr, required);
      if (row.exclusion) rows.set(pr.number, row);
      else {
        const rpmTransaction = await correlate(
          pr.commits.nodes[0]!.commit.statusCheckRollup?.contexts,
          row.head,
          (path) => {
            requireState(
              remainingRuns-- > 0,
              "trial workflow read limit exceeded",
            );
            return get(path);
          },
        );
        rows.set(pr.number, { ...row, rpmTransaction });
      }
    }
    if (!result.pageInfo.hasNextPage)
      return {
        at: new Date().toISOString(),
        required,
        rows: [...rows.values()],
      };
    after = result.pageInfo.endCursor;
    requireState(after, "missing page cursor");
  }
  throw new Error("trial page limit exceeded");
}
