import { z } from "zod";
import { positiveInteger, requireState, sha } from "./evidence.ts";
import { rpmRepository } from "./rpm-workflow.ts";
import { linearCommits } from "./release-evidence.ts";
import { githubRpmRun } from "./approvals.ts";

// Never accept a command from the PR description, an edited comment, or an
// old head. A later comment (including /cancel) withdraws the request.
const intent = z.object({
  data: z.object({
    repository: z.object({
      id: z.literal(rpmRepository),
      pullRequest: z.object({
        number: positiveInteger,
        state: z.literal("OPEN"),
        isDraft: z.literal(false),
        baseRefName: z.literal("main"),
        baseRefOid: sha,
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

export async function requested(
  token: string,
  pr: number,
  head: string,
  parent: string,
  request: typeof fetch = fetch,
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
 id pullRequest(number:$pr){number state isDraft baseRefName baseRefOid headRefOid
 mergeQueueEntry{id} autoMergeRequest{enabledAt}
 comments(last:1){nodes{author{__typename ... on User{databaseId}} authorAssociation body createdAt lastEditedAt}}
 }}}`,
      variables: { pr },
    }),
  });
  requireState(reply.ok, "merge intent unavailable");
  const parsed = intent.safeParse(await reply.json());
  if (!parsed.success) return false;
  const pull = parsed.data.data.repository.pullRequest;
  const comment = pull.comments.nodes[0]!;
  const age = Date.now() - Date.parse(comment.createdAt);
  return (
    pull.number === pr &&
    pull.headRefOid === head &&
    pull.baseRefOid === parent &&
    comment.body === "/land " + head &&
    age >= 0 &&
    age < 1800000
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
    if (
      mode === "active" &&
      !(await requested(token, pr, r.head, r.base, request))
    )
      continue;
    const rpmRun = await githubRpmRun(token, request)(pr, r.head);
    const commits = await linearCommits(r.base, r.head, token, request);
    return { pr, head: r.head, base: r.base, rpmRun, commits };
  }
  return null;
}
