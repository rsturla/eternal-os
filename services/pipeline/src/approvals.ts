import { requireState, type Candidate } from "./evidence.ts";

const ENDPOINT = "https://api.github.com/graphql";

export type Approvals = "approved" | "rejected" | "unavailable" | "expired";

export interface RepositoryConfig {
  repository: string;
  branch: string;
  token: string;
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
interface PullRequest {
  state?: string;
  isDraft?: boolean;
  baseRefName?: string;
  headRefOid?: string;
  reviewDecision?: string;
  author?: { login?: string };
  latestOpinionatedReviews?: {
    pageInfo?: { hasNextPage?: boolean };
    nodes?: Review[];
  };
}

// Safe aliases: each alias is index-generated, so input cannot inject.
function buildQuery(count: number) {
  const fields =
    "state isDraft baseRefName headRefOid reviewDecision " +
    "author { login } " +
    "latestOpinionatedReviews(first: 100) { " +
    "pageInfo { hasNextPage } " +
    "nodes { state commit { oid } author { __typename login } } }";
  const names = Array.from({ length: count }, (_, i) => `p${i}`);
  const params = names.map((name) => `$${name}: Int!`).join(", ");
  const aliases = names
    .map((name) => `${name}: pullRequest(number: $${name}) { ${fields} }`)
    .join(" ");
  return (
    `query Approvals($owner: String!, $name: String!, ${params}) ` +
    `{ repository(owner: $owner, name: $name) { ${aliases} } }`
  );
}

function verdict(
  branch: string,
  head: string,
  pr: PullRequest | null | undefined,
): Exclude<Approvals, "expired"> {
  if (!pr) return "unavailable";
  if (pr.state !== "OPEN" || pr.isDraft !== false) return "rejected";
  if (pr.baseRefName !== branch || pr.headRefOid !== head) return "rejected";
  if (pr.reviewDecision !== "APPROVED") return "rejected";
  const author = pr.author?.login;
  if (!author) return "rejected";
  const reviews = pr.latestOpinionatedReviews;
  if (!reviews?.pageInfo || !Array.isArray(reviews.nodes)) return "unavailable";
  if (reviews.pageInfo.hasNextPage === true) return "rejected";
  if (reviews.pageInfo.hasNextPage !== false) return "unavailable";
  if (reviews.nodes.some((r) => r.state === "CHANGES_REQUESTED"))
    return "rejected";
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
): Promise<Approvals> {
  requireState(heads.length >= 1 && heads.length <= 64, "invalid heads");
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
    const response = await request(ENDPOINT, {
      method: "POST",
      redirect: "error",
      signal: AbortSignal.timeout(Math.max(1, sendBefore - Date.now())),
      headers: {
        Authorization: `Bearer ${config.token}`,
        "User-Agent": "eternal-os-pipeline",
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ query: buildQuery(heads.length), variables }),
    });
    if (!response.ok) return "unavailable";
    const payload = (await response.json()) as {
      data?: { repository?: Record<string, PullRequest | null> | null };
      errors?: unknown[];
    };
    if (payload.errors?.length) return "unavailable";
    const repository = payload.data?.repository;
    if (!repository) return "unavailable";
    for (const [i, h] of heads.entries()) {
      const result = verdict(config.branch, h.head, repository[`p${i}`]);
      if (result !== "approved") return result;
    }
    return "approved";
  }

  const answer = await withinDeadline(sendBefore, probe()).catch(
    () => "unavailable" as const,
  );
  if (answer === deadlineHit || Date.now() >= sendBefore) return "expired";
  return answer;
}
