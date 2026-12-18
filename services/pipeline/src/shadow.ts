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
      commits(last:1){ totalCount nodes{commit{statusCheckRollup{state}}} }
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
  const rows = new Map<number, ReturnType<typeof observe>>();
  let after: string | null = null;
  for (let i = 0; i < 10; i++) {
    const result: Page = page.parse(
      await get("graphql", JSON.stringify({ query, variables: { after } })),
    ).data.repository.pullRequests;
    for (const pr of result.nodes) {
      requireState(!rows.has(pr.number), "duplicate PR during pagination");
      rows.set(pr.number, observe(pr, required));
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
