import { proposal, requireState, sha } from "./evidence.ts";
import type { Prepared } from "./prepared-release.ts";

function reader(token: string, request: typeof fetch, signal: AbortSignal) {
  async function get(path: string) {
    const response = await request(
      "https://api.github.com/repos/rsturla/eternal-os/" + path,
      {
        headers: {
          Authorization: "Bearer " + token,
          "User-Agent": "eternal-pipeline",
        },
        signal,
        redirect: "manual",
      },
    );
    requireState(response.ok, "release evidence unavailable");
    return (await response.json()) as Record<string, any>;
  }
  return get;
}

// Require every edge, including the first link to the common ancestor.
// A successful comparison alone can include merge commits or omit pages.
export async function compareHistory(
  base: string,
  head: string,
  token: string,
  request: typeof fetch = fetch,
  signal = AbortSignal.timeout(12000),
) {
  const get = reader(token, request, signal);
  const data = await get(
    "compare/" + sha.parse(base) + "..." + sha.parse(head),
  );
  const ancestor = sha.parse(data.merge_base_commit?.sha);
  const behind = ancestor !== base;
  requireState(
    (behind
      ? data.status === "diverged" &&
        Number.isSafeInteger(data.behind_by) &&
        data.behind_by > 0
      : data.status === "ahead" && data.behind_by === 0) &&
      Array.isArray(data.commits) &&
      data.total_commits === data.commits.length &&
      data.ahead_by === data.total_commits,
    "incomplete comparison",
  );
  const commits = proposal.shape.commits.parse(
    data.commits.map((c: { sha: string }) => c.sha),
  );
  requireState(
    commits.at(-1) === head &&
      !commits.includes(base) &&
      new Set([ancestor, ...commits]).size === commits.length + 1 &&
      commits.every(
        (_, i) =>
          data.commits[i].parents?.length === 1 &&
          data.commits[i].parents[0].sha ===
            (i === 0 ? ancestor : commits[i - 1]),
      ),
    "nonlinear history",
  );
  return { commits, behind };
}

export async function linearCommits(
  ...args: Parameters<typeof compareHistory>
) {
  const { commits, behind } = await compareHistory(...args);
  requireState(!behind, "branch behind main");
  return commits;
}

// The controller has already verified both architectures and the sealed input
// set. Recheck the immutable identities against GitHub at signature time.
export async function verifyRelease(
  { ready, source, ref, change }: Prepared,
  token: string,
  request: typeof fetch = fetch,
) {
  const signal = AbortSignal.timeout(12000);
  const get = reader(token, request, signal);
  async function commit(oid: string, parents: string[]) {
    const data = await get("git/commits/" + oid);
    requireState(
      data.sha === oid &&
        data.tree?.sha === ready.tree &&
        data.parents?.length === parents.length &&
        parents.every((id, index) => data.parents[index].sha === id),
      "wrong prepared tree or parents",
    );
  }
  async function run(id: number) {
    const r = await get("actions/runs/" + id);
    requireState(
      r.id === id &&
        r.repository?.id === 1449535699 &&
        r.workflow_id === 410486119 &&
        r.path === ".github/workflows/ci.yml" &&
        r.event === (ref === "" ? "pull_request" : "workflow_dispatch") &&
        r.run_attempt === 1 &&
        r.head_sha === source &&
        (ref === "" || r.head_branch === ref) &&
        r.status === "completed" &&
        r.conclusion === "success",
      "wrong preparation workflow",
    );
  }
  async function artifact(
    run: number,
    name: string,
    digest: string,
    id?: number,
  ) {
    const result = await get(
      "actions/runs/" + run + "/artifacts?name=" + name + "&per_page=2",
    );
    const a = result.artifacts?.[0];
    requireState(
      result.total_count === 1 &&
        result.artifacts.length === 1 &&
        a.name === name &&
        a.expired === false &&
        a.workflow_run?.id === run &&
        a.workflow_run.head_sha === source &&
        a.digest === digest &&
        (id === undefined || a.id === id),
      "wrong prepared artifact",
    );
  }
  const { commits } = change;
  if (ready.landing) {
    const original = await compareHistory(
      ready.base,
      ready.head,
      token,
      request,
      signal,
    );
    requireState(
      original.behind && original.commits.length === commits.length,
      "wrong reviewed history",
    );
  }
  if (commits.length > 1) {
    const actual = await linearCommits(
      ready.base,
      commits.at(-1)!,
      token,
      request,
      signal,
    );
    requireState(
      actual.length === commits.length &&
        actual.every((oid, i) => oid === commits[i]),
      "wrong signed history",
    );
  }
  await Promise.all([
    commit(commits.at(-1)!, [commits.at(-2) ?? ready.base]),
    ref === "" || ready.landing
      ? undefined
      : commit(source, [ready.base, ready.head]),
    run(ready.lint),
  ]);
  const c = ready.candidate;
  if (c)
    await Promise.all([
      run(c.run),
      artifact(c.run, "release-candidate", c.digest, c.id),
      artifact(c.inputs, "acceptance-inputs", c.pool),
    ]);
}
