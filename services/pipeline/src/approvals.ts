import {
  rpmVerdict,
  rpmCheck,
  rpmFields,
  rpmRepository,
} from "./rpm-workflow.ts";
import {
  positiveInteger,
  requireState,
  sha,
  type Candidate,
} from "./evidence.ts";

const ENDPOINT = "https://api.github.com/graphql";

export type Phase = "admission" | "confirmation";
export type Approvals = "approved" | "rejected" | "unavailable" | "expired";

// A required GitHub check. An appId binds a check run to the GitHub App
// that must own it. A null appId means a classic status context, where the
// context name alone is trusted.
export type RequiredCheck = {
  name: string;
  appId: number | null;
  evidence?: "rpm-workflow" | undefined;
};

export interface RepositoryConfig {
  repository: string;
  // GraphQL repository node ID. When configured, the response must prove
  // that the owner/name target has this exact identity.
  repositoryId?: string;
  branch: string;
  token: string;
  // The installed policy. The list is explicit. An empty list means that no
  // checks are required. There is no fallback for a missing list.
  requiredChecks: readonly RequiredCheck[];
  requiredApprovals?: 0 | 1;
}

const deadlineHit = Symbol("deadline");

// A timed-out read can still finish. Only race read-only operations.
async function withinDeadline<T>(
  sendBefore: number,
  work: Promise<T>,
): Promise<T | typeof deadlineHit> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  return Promise.race([
    work,
    new Promise<typeof deadlineHit>((resolve) => {
      timer = setTimeout(() => resolve(deadlineHit), sendBefore - Date.now());
    }),
  ]).finally(() => clearTimeout(timer));
}

interface Review {
  state?: string;
  commit?: { oid?: string };
  author?: { __typename?: string; login?: string };
}
export interface PullRequest {
  state?: string;
  isDraft?: boolean;
  baseRefName?: string;
  headRefOid?: string;
  reviewDecision?: string | null;
  author?: { login?: string };
  latestOpinionatedReviews?: {
    pageInfo?: { hasNextPage?: boolean };
    nodes?: Review[];
  };
  commits?: {
    nodes?: ({ commit?: CommitEvidence } | null)[];
  };
}

interface Repository {
  id?: unknown;
  [pullRequest: string]: PullRequest | null | unknown;
}

interface CommitEvidence {
  checkSuites?: unknown;
  oid?: string;
  statusCheckRollup?: {
    contexts?: {
      pageInfo?: { hasNextPage?: boolean };
      nodes?: ContextNode[];
    } | null;
  } | null;
}

interface ContextNode {
  __typename?: string;
  // CheckRun fields.
  name?: string;
  status?: string;
  conclusion?: string | null;
  checkSuite?: { app?: { databaseId?: number } | null } | null;
  // StatusContext fields.
  targetUrl?: string;
  context?: string;
  state?: string;
}

export const approvalFields =
  "state isDraft baseRefName headRefOid reviewDecision " +
  "author { login } " +
  "latestOpinionatedReviews(first: 100) { " +
  "pageInfo { hasNextPage } " +
  "nodes { state commit { oid } author { __typename login } } } " +
  "commits(last: 1) { nodes { commit { oid " +
  "statusCheckRollup { contexts(first: 100) { pageInfo { hasNextPage } " +
  "nodes { __typename " +
  "... on CheckRun { name status conclusion " +
  "checkSuite { app { databaseId } } } " +
  "... on StatusContext { context state } } } } } } }";

// Safe aliases: each alias is index-generated, so input cannot inject.
export function buildQuery(count: number, rpm = false) {
  const names = Array.from({ length: count }, (_, i) => `p${i}`);
  const params = names.map((name) => `$${name}: Int!`).join(", ");
  const aliases = names
    .map(
      (name) =>
        `${name}: pullRequest(number: $${name}) { ${approvalFields} ${rpm ? rpmFields : ""} }`,
    )
    .join(" ");
  return (
    `query Approvals($owner: String!, $name: String!, ${params}) ` +
    `{ repository(owner: $owner, name: $name) { id ${aliases} } }`
  );
}

// A context matches a required check only when the name and the owning app
// both agree. A same-name context from any other source is a spoof attempt
// and never satisfies the requirement.
function matches(need: RequiredCheck, node: ContextNode): boolean {
  if (need.appId === null) {
    return node.__typename === "StatusContext" && node.context === need.name;
  }
  return (
    node.__typename === "CheckRun" &&
    node.name === need.name &&
    node.checkSuite?.app?.databaseId === need.appId
  );
}

// "success" is a completed CheckRun with conclusion SUCCESS, or a
// StatusContext with state SUCCESS. "pending" is a check that has not
// completed. Malformed evidence is treated like pending: never definitive.
function outcomeOf(node: ContextNode): "success" | "failure" | "pending" {
  if (node.__typename === "CheckRun") {
    if (node.status !== "COMPLETED") return "pending";
    if (node.conclusion === "SUCCESS") return "success";
    if (typeof node.conclusion === "string") return "failure";
    return "pending";
  }
  if (node.state === "SUCCESS") return "success";
  if (node.state === "FAILURE" || node.state === "ERROR") return "failure";
  return "pending";
}

// Required checks are verified against the exact frozen head commit only.
// The evidence must be complete, unambiguous and not truncated. The
// aggregate rollup state is never trusted.
export function checkVerdict(
  required: readonly RequiredCheck[],
  head: string,
  pr: PullRequest | null | undefined,
  prNumber?: number,
  rpmRun?: number,
  phase: Phase = "admission",
): Exclude<Approvals, "expired"> {
  if (required.length === 0) return "approved";
  if (!pr) return "unavailable";
  const nodes = pr.commits?.nodes;
  if (!Array.isArray(nodes) || nodes.length !== 1) return "unavailable";
  const commit = nodes[0]?.commit;
  if (!commit || commit.oid !== head) return "unavailable";
  const contexts = commit.statusCheckRollup?.contexts;
  if (!contexts?.pageInfo || !Array.isArray(contexts.nodes))
    return "unavailable";
  // A truncated context page can hide evidence. Anything but an explicit
  // false is incomplete.
  if (contexts.pageInfo.hasNextPage !== false) return "unavailable";
  let incomplete = false;
  for (const need of required) {
    if (need.evidence === "rpm-workflow") {
      if (need.name !== rpmCheck.name || need.appId !== rpmCheck.appId)
        return "unavailable";
      const result = rpmVerdict(
        head,
        commit.checkSuites,
        contexts.nodes,
        prNumber,
        rpmRun,
        phase === "confirmation" && pr.state === "MERGED",
      );
      if (result === "rejected") return result;
      if (result === "unavailable") incomplete = true;
      continue;
    }
    const outcomes = new Set(
      contexts.nodes.filter((node) => matches(need, node)).map(outcomeOf),
    );
    if (outcomes.size !== 1 || outcomes.has("pending")) incomplete = true;
    else if (outcomes.has("failure")) return "rejected";
  }
  return incomplete ? "unavailable" : "approved";
}

export function productionChecks(required: readonly RequiredCheck[]) {
  return ["Commits", "Lint / Lint", "RPM freshness", rpmCheck.name].every(
    (name) =>
      required.some(
        (check) => check.name === name && check.appId === rpmCheck.appId,
      ),
  );
}

export function reviewVerdict(
  phase: Phase,
  branch: string,
  head: string,
  pr: PullRequest | null | undefined,
  requiredApprovals: 0 | 1 = 1,
): Exclude<Approvals, "expired"> {
  if (!pr) return "unavailable";
  // GitHub can mark a PR merged as soon as its head reaches the branch.
  const landed = phase === "confirmation" && pr.state === "MERGED";
  if ((!landed && pr.state !== "OPEN") || pr.isDraft !== false)
    return "rejected";
  if (pr.baseRefName !== branch || pr.headRefOid !== head) return "rejected";
  if (
    pr.reviewDecision !== "APPROVED" &&
    !(requiredApprovals === 0 && pr.reviewDecision === null)
  )
    return "rejected";
  const author = pr.author?.login;
  if (!author) return "rejected";
  const reviews = pr.latestOpinionatedReviews;
  if (!reviews?.pageInfo || !Array.isArray(reviews.nodes)) return "unavailable";
  if (reviews.pageInfo.hasNextPage === true) return "rejected";
  if (reviews.pageInfo.hasNextPage !== false) return "unavailable";
  if (reviews.nodes.some((r) => r.state === "CHANGES_REQUESTED"))
    return "rejected";
  if (requiredApprovals === 0)
    return reviews.nodes.every((r) => r.state === "APPROVED")
      ? "approved"
      : "unavailable";
  // Only a human, other than the PR author, on the exact head commit counts.
  const fresh = reviews.nodes.some(
    (r) =>
      r.state === "APPROVED" &&
      r.commit?.oid === head &&
      r.author?.__typename === "User" &&
      typeof r.author.login === "string" &&
      r.author.login !== "" &&
      r.author.login.toLowerCase() !== author.toLowerCase(),
  );
  return fresh ? "approved" : "rejected";
}

// Read-only. One bounded GraphQL query; no mutation is sent.
export async function checkApprovals(
  config: RepositoryConfig,
  heads: Candidate["heads"],
  sendBefore: number,
  request: typeof fetch = fetch,
  phase: Phase = "admission",
): Promise<Approvals> {
  requireState(heads.length >= 1 && heads.length <= 64, "invalid heads");
  requireState(Array.isArray(config.requiredChecks), "invalid requiredChecks");
  for (const need of config.requiredChecks) {
    requireState(
      !!need &&
        typeof need === "object" &&
        typeof need.name === "string" &&
        need.name.trim() !== "" &&
        (need.evidence === undefined ||
          (need.evidence === "rpm-workflow" &&
            need.name === rpmCheck.name &&
            need.appId === rpmCheck.appId)) &&
        (need.appId === null ||
          (typeof need.appId === "number" &&
            Number.isSafeInteger(need.appId) &&
            need.appId > 0)),
      "invalid requiredChecks",
    );
  }
  const rpm = config.requiredChecks.some((c) => c.evidence === "rpm-workflow");
  if (config.requiredApprovals === 0)
    requireState(
      productionChecks(config.requiredChecks),
      "missing production checks",
    );
  if (rpm || config.requiredApprovals === 0)
    requireState(
      config.repositoryId === rpmRepository &&
        config.repository === "rsturla/eternal-os" &&
        config.branch === "main",
      "invalid RPM workflow target",
    );
  if (rpm && (heads.length !== 1 || !heads[0]?.rpmRun)) return "unavailable";
  const [owner, name, extra] = config.repository.split("/");
  requireState(
    extra === undefined &&
      !!owner &&
      !!name &&
      /^[A-Za-z0-9_.-]+$/.test(owner) &&
      /^[A-Za-z0-9_.-]+$/.test(name),
    "invalid repository",
  );
  if (Date.now() >= sendBefore) return "expired";

  const variables: Record<string, string | number> = { owner, name };
  heads.forEach((h, i) => {
    variables[`p${i}`] = h.pr;
  });

  async function probe(): Promise<Exclude<Approvals, "expired">> {
    const repository = await readRepository(
      config.token,
      config.repositoryId,
      buildQuery(heads.length, rpm),
      variables,
      sendBefore,
      request,
    );
    if (!repository) return "unavailable";
    // A definitive rejection anywhere in the batch must survive a
    // simultaneous outage or pending check on a different PR.
    let incomplete = false;
    for (const [i, h] of heads.entries()) {
      const pr = repository[`p${i}`] as PullRequest | null | undefined;
      const approval = reviewVerdict(
        phase,
        config.branch,
        h.head,
        pr,
        config.requiredApprovals,
      );
      const checks = checkVerdict(
        config.requiredChecks,
        h.head,
        pr,
        h.pr,
        h.rpmRun,
        phase,
      );
      if (approval === "rejected" || checks === "rejected") return "rejected";
      if (approval !== "approved" || checks !== "approved") incomplete = true;
    }
    return incomplete ? "unavailable" : "approved";
  }

  const answer = await withinDeadline(sendBefore, probe()).catch(
    () => "unavailable" as const,
  );
  if (answer === deadlineHit || Date.now() >= sendBefore) return "expired";
  return answer;
}

async function readRepository(
  token: string,
  repositoryId: string | undefined,
  query: string,
  variables: Record<string, string | number>,
  sendBefore: number,
  request: typeof fetch,
) {
  const response = await request(ENDPOINT, {
    method: "POST",
    redirect: "manual",
    signal: AbortSignal.timeout(Math.max(1, sendBefore - Date.now())),
    headers: {
      Authorization: `Bearer ${token}`,
      "User-Agent": "eternal-os-pipeline",
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ query, variables }),
  });
  if (!response.ok) return null;
  const payload = (await response.json()) as {
    data?: { repository?: Repository | null };
    errors?: unknown[];
  };
  if (payload.errors?.length) return null;
  const repository = payload.data?.repository;
  if (!repository) return null;
  if (repositoryId !== undefined && repository.id !== repositoryId) return null;
  return repository;
}

// Resolve before reservation. Both signers see the run ID and admission
// repeats the full check against GitHub before sending the update.
export function githubRpmRun(token: string, request: typeof fetch = fetch) {
  return async (pr: number, head: string) => {
    positiveInteger.parse(pr);
    sha.parse(head);
    const repository = await readRepository(
      token,
      rpmRepository,
      buildQuery(1, true),
      { owner: "rsturla", name: "eternal-os", p0: pr },
      Date.now() + 15000,
      request,
    );
    const pull = repository?.p0 as PullRequest | undefined;
    requireState(
      pull?.headRefOid === head &&
        pull.baseRefName === "main" &&
        pull.state === "OPEN" &&
        pull.isDraft === false,
      "stale RPM candidate",
    );
    const status =
      pull.commits?.nodes?.[0]?.commit?.statusCheckRollup?.contexts?.nodes?.find(
        (c) => c.context === rpmCheck.name,
      );
    const run = Number(status?.targetUrl?.split("/").at(-1));
    requireState(positiveInteger.safeParse(run).success, "missing RPM run");
    requireState(
      checkVerdict([rpmCheck], head, pull, pr, run) === "approved",
      "unverified RPM run",
    );
    return run;
  };
}
