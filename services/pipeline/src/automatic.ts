import { z } from "zod";
import { positiveInteger, requireState, sha } from "./evidence.ts";
import { rpmRepository } from "./rpm-workflow.ts";
import { compareHistory } from "./release-evidence.ts";
import { safeBranch } from "./git-contract.ts";
import { githubRpmRun } from "./approvals.ts";

// Never accept a command from the PR description, an edited comment, or an
// old head. A later comment (including /cancel) withdraws the request.
const intent = z.object({
  data: z.object({
    repository: z.object({
      id: z.literal(rpmRepository),
      pullRequest: z.object({
        number: positiveInteger,
        id: z.string().optional(),
        headRepository: z.object({ id: z.string() }).nullish(),
        headRefName: z.string().optional(),
        headRef: z.object({ branchProtectionRule: z.unknown() }).nullish(),
        state: z.literal("OPEN"),
        isDraft: z.literal(false),
        baseRefName: z.literal("main"),
        // baseRefOid can still describe the PR's original base after main advances.
        baseRef: z.object({ target: z.object({ oid: sha }) }),
        headRefOid: sha,
        mergeQueueEntry: z.null(),
        autoMergeRequest: z.null(),
        comments: z.object({
          nodes: z
            .array(
              z.object({
                author: z.object({
                  __typename: z.literal("User"),
                  databaseId: z.literal(46304672),
                }),
                authorAssociation: z.enum(["OWNER", "MEMBER", "COLLABORATOR"]),
                id: z.string().optional(),
                body: z.string(),
                createdAt: z.iso.datetime(),
                lastEditedAt: z.null(),
              }),
            )
            .length(1),
        }),
      }),
    }),
  }),
  errors: z.array(z.never()).optional(),
});

// The scheduler can first see a comment after another push. Use GitHub's
// ref history, never contributor-controlled Git dates, to bind a bare /land.
// Equal timestamps are ambiguous because GitHub reports whole seconds.
const branchActivity = z
  .array(
    z.object({
      ref: z.string(),
      after: sha,
      timestamp: z.iso.datetime(),
      activity_type: z.enum(["push", "force_push", "branch_creation"]),
    }),
  )
  .length(1);

async function headPredatesCommand(
  token: string,
  branch: string,
  head: string,
  created: number,
  request: typeof fetch,
) {
  const ref = "refs/heads/" + branch;
  const url = new URL(
    "https://api.github.com/repos/rsturla/eternal-os/activity",
  );
  url.search = new URLSearchParams({
    ref,
    direction: "desc",
    per_page: "1",
  }).toString();
  try {
    const response = await request(url.toString(), {
      redirect: "manual",
      headers: {
        Authorization: `Bearer ${token}`,
        "User-Agent": "eternal-pipeline",
      },
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) return false;
    const parsed = branchActivity.safeParse(await response.json());
    const latest = parsed.success && parsed.data[0];
    return (
      !!latest &&
      latest.ref === ref &&
      latest.after === head &&
      Date.parse(latest.timestamp) < created
    );
  } catch {
    return false;
  }
}

async function command(
  token: string,
  pr: number,
  head: string,
  parent: string,
  request: typeof fetch = fetch,
  checkProtection = false,
) {
  const reply = await request("https://api.github.com/graphql", {
    method: "POST",
    redirect: "manual",
    signal: AbortSignal.timeout(10000),
    headers: {
      Authorization: "Bearer " + token,
      "User-Agent": "eternal-pipeline",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      query: `query($pr:Int!){repository(owner:"rsturla",name:"eternal-os"){
 id pullRequest(number:$pr){id headRepository{id} headRefName ${checkProtection ? "headRef{branchProtectionRule{id}}" : ""} number state isDraft baseRefName baseRef{target{oid}} headRefOid
 mergeQueueEntry{id} autoMergeRequest{enabledAt}
 comments(last:1){nodes{id author{__typename ... on User{databaseId}} authorAssociation body createdAt lastEditedAt}}
 }}}`,
      variables: { pr },
    }),
  });
  requireState(reply.ok, "merge intent unavailable");
  const parsed = intent.safeParse(await reply.json());
  if (!parsed.success) return null;
  const pull = parsed.data.data.repository.pullRequest;
  const comment = pull.comments.nodes[0]!;
  const created = Date.parse(comment.createdAt);
  const age = Date.now() - created;
  if (
    pull.number !== pr ||
    pull.headRefOid !== head ||
    pull.baseRef.target.oid !== parent ||
    !(age >= 0 && age < 1800000)
  )
    return null;
  if (comment.body === "/land " + head) return pull;
  if (
    comment.body !== "/land" ||
    pull.headRepository?.id !== rpmRepository ||
    !pull.headRefName ||
    !safeBranch(pull.headRefName)
  )
    return null;
  return (await headPredatesCommand(
    token,
    pull.headRefName,
    head,
    created,
    request,
  ))
    ? pull
    : null;
}

export async function requested(...args: Parameters<typeof command>) {
  return !!(await command(...args));
}

export type Refresh = {
  pr: number;
  head: string;
  base: string;
  comment: string;
  pullId: string;
  branch: string;
};
function refreshTarget(
  pull: Awaited<ReturnType<typeof command>>,
  checkProtection = false,
): Refresh | null {
  const comment = pull?.comments.nodes[0]?.id;
  const branch = pull?.headRefName;
  if (
    !pull?.id ||
    !comment ||
    pull.headRepository?.id !== rpmRepository ||
    !branch ||
    !safeBranch(branch) ||
    /^(main$|ci\/|gh-readonly-queue\/|release(?:$|\/))/i.test(branch) ||
    (checkProtection && pull.headRef?.branchProtectionRule !== null)
  )
    return null;
  return {
    pr: pull.number,
    head: pull.headRefOid,
    base: pull.baseRef.target.oid,
    comment,
    pullId: pull.id,
    branch,
  };
}

export async function refreshBranch(
  target: Refresh,
  token: string,
  request: typeof fetch = fetch,
) {
  const { pr, head, base, comment, pullId, branch } = target;
  const current = refreshTarget(
    await command(token, pr, head, base, request, true),
    true,
  );
  requireState(
    current &&
      current.comment === comment &&
      current.pullId === pullId &&
      current.branch === branch,
    "stale rebase request",
  );
  const result = await request("https://api.github.com/graphql", {
    method: "POST",
    redirect: "manual",
    signal: AbortSignal.timeout(10000),
    headers: {
      Authorization: "Bearer " + token,
      "User-Agent": "eternal-pipeline",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      query: `mutation($input:UpdatePullRequestBranchInput!){updatePullRequestBranch(input:$input){clientMutationId pullRequest{id}}}`,
      variables: {
        input: {
          pullRequestId: pullId,
          expectedHeadOid: head,
          updateMethod: "REBASE",
          clientMutationId: comment,
        },
      },
    }),
  });
  requireState(result.ok, "rebase response unavailable");
  const reply = z.object({
    errors: z.array(z.never()).optional(),
    data: z.object({
      updatePullRequestBranch: z.object({
        clientMutationId: z.literal(comment),
        pullRequest: z.object({ id: z.literal(pullId) }),
      }),
    }),
  });
  requireState(
    reply.safeParse(await result.json()).success,
    "rebase unconfirmed",
  );
}

const record = z.object({
  state: z.object({
    commit: sha,
    unpublished: z.array(z.unknown()),
    ready: z.record(z.string(), z.object({ head: sha, base: sha })),
  }),
});
export async function selectPrepared(
  input: unknown,
  mode: "observe" | "active",
  load: () => Promise<string>,
  request: typeof fetch = fetch,
) {
  const { state } = record.parse(input);
  if (state.unpublished.length) return null;
  const entries = Object.entries(state.ready).filter(
    ([, r]) => r.base === state.commit,
  );
  if (!entries.length) return null;
  const token = await load();
  // Bound requests per tick and rotate the starting point to avoid starvation.
  const start = Math.floor(Date.now() / 60000) % entries.length;
  for (let i = 0; i < Math.min(3, entries.length); i++) {
    const [number, r] = entries[(start + i) % entries.length]!;
    const pr = positiveInteger.parse(Number(number));
    requireState(String(pr) === number, "invalid preparation");
    const pull =
      mode === "active"
        ? await command(token, pr, r.head, r.base, request)
        : null;
    if (mode === "active" && !pull) continue;
    const { behind, commits } = await compareHistory(
      r.base,
      r.head,
      token,
      request,
    );
    if (behind) {
      const refresh = refreshTarget(pull);
      if (refresh) return { refresh };
      continue;
    }
    const rpmRun = await githubRpmRun(token, request)(pr, r.head);
    return { pr, head: r.head, base: r.base, rpmRun, commits };
  }
  return null;
}
