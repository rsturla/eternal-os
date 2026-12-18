import { requireState } from "./evidence.ts";
import type { Prepared } from "./prepared-release.ts";

// The controller has already verified both architectures and the sealed input
// set. Recheck the immutable identities against GitHub at signature time.
export async function verifyRelease(
  { ready, source, ref }: Prepared,
  token: string,
  request: typeof fetch = fetch,
) {
  const signal = AbortSignal.timeout(12000);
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
        r.event === "workflow_dispatch" &&
        r.run_attempt === 1 &&
        r.head_sha === source &&
        r.head_branch === ref &&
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
  await Promise.all([
    commit(ready.head, [ready.base]),
    commit(source, [ready.base, ready.head]),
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
