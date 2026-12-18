import { compareSelection } from "./shadow-selection.ts";
import assert from "node:assert/strict";
import { test } from "node:test";
import { sample } from "../src/shadow.ts";

const id = "R_kgDOVmYo0w";
const head = "a".repeat(40);
const checks = {
  protected: true,
  commit: { sha: "b".repeat(40) },
  protection: {
    required_status_checks: { checks: [{ context: "build", app_id: 42 }] },
  },
};
const complete = { hasNextPage: false };
function pr(number: number, classic = false) {
  const context = classic
    ? { __typename: "StatusContext", context: "build", state: "SUCCESS" }
    : {
        __typename: "CheckRun",
        name: "build",
        status: "COMPLETED",
        conclusion: "SUCCESS",
        checkSuite: { app: { databaseId: 42 } },
      };
  return {
    number,
    state: "OPEN",
    headRepository: { id },
    headRefOid: head,
    baseRefOid: "b".repeat(40),
    baseRefName: "main",
    isDraft: false,
    author: { login: "maker" },
    reviewDecision: "APPROVED",
    latestOpinionatedReviews: {
      pageInfo: complete,
      nodes: [
        {
          state: "APPROVED",
          commit: { oid: head },
          author: { __typename: "User", login: "other" },
        },
      ],
    },
    commits: {
      totalCount: 1,
      nodes: [
        {
          commit: {
            oid: head,
            parents: { nodes: [{ oid: "b".repeat(40) }] },
            statusCheckRollup: {
              state: "SUCCESS",
              contexts: { pageInfo: complete, nodes: [context] },
            },
          },
        },
      ],
    },
  };
}
function response(nodes: unknown[], endCursor: string | null = null) {
  return {
    data: {
      repository: {
        id,
        pullRequests: {
          nodes,
          pageInfo: { hasNextPage: !!endCursor, endCursor },
        },
      },
    },
  };
}
test("shadow reads only the production branch and PR evidence and keeps CI separate", async () => {
  let calls = 0;
  const report = await sample("secret", async (url, init) => {
    assert.equal(init?.redirect, "manual");
    if (!calls++) {
      assert.equal(
        url,
        "https://api.github.com/repos/rsturla/eternal-os/branches/main",
      );
      assert.equal(init?.method, "GET");
      return Response.json(checks);
    }
    assert.equal(url, "https://api.github.com/graphql");
    const { query, variables } = JSON.parse(String(init?.body));
    assert.match(query, /^query Shadow/);
    assert.doesNotMatch(query, /mutation/i);
    assert.equal(variables.after, calls === 2 ? null : "next");
    return Response.json(
      calls === 2
        ? response([pr(1), pr(2, true)], "next")
        : response([
            { ...pr(3), isDraft: true },
            { ...pr(4), headRepository: null },
            { ...pr(5), reviewDecision: null },
          ]),
    );
  });
  assert.deepEqual(
    report.rows.map((r) => r.wouldPass),
    [true, false, false, false, false],
  );
  assert.equal(report.rows[1]?.ci, "SUCCESS");
  assert.deepEqual(report.rows[1]?.classicStatuses, ["build"]);
  assert.deepEqual(report.rows[1]?.missingEvidence, ["build"]);
  assert.equal(report.rows[2]?.exclusion, "draft");
  assert.equal(report.rows[3]?.exclusion, "fork-or-deleted");
  assert.equal(report.rows[4]?.review, "rejected");
  assert.doesNotMatch(JSON.stringify(report), /secret|maker/);
});
test("partial, repeated and inconsistent samples never produce a report", async () => {
  for (const payload of [
    { ...response([]), errors: [{}] },
    response([pr(1), pr(1)]),
    response([{ ...pr(1), headRefOid: "c".repeat(40) }]),
    { data: { repository: null } },
  ]) {
    await assert.rejects(
      sample("dummy", async (_, init) =>
        Response.json(init?.method === "GET" ? checks : payload),
      ),
    );
  }
});

const rpm = {
  __typename: "StatusContext",
  context: "RPM transaction",
  description: "RPM closure and acceptance passed",
  state: "SUCCESS",
  creator: { __typename: "Bot", id: "MDM6Qm90NDE4OTgyODI=" },
  targetUrl: "https://github.com/rsturla/eternal-os/actions/runs/123",
};
const run = {
  id: 123,
  workflow_id: 410486119,
  check_suite_id: 456,
  run_attempt: 1,
  repository: { node_id: id },
  head_sha: head,
  path: ".github/workflows/ci.yml",
  event: "workflow_dispatch",
  status: "completed",
  conclusion: "success",
};
const exported = {
  id: 7,
  name: "RPM wave / Export accepted transaction",
  head_sha: head,
  check_suite: { id: 456 },
  app: { id: 15368 },
  status: "completed",
  conclusion: "success",
  details_url: rpm.targetUrl + "/job/7",
};
const reporter = {
  ...exported,
  id: 8,
  details_url: rpm.targetUrl + "/job/8",
  name: "RPM wave / Report transaction failure",
  conclusion: "skipped",
};
const suite = { total_count: 2, check_runs: [exported, reporter] };
async function trial(
  nodes: unknown[],
  result: unknown = run,
  truncated = false,
  jobs: unknown = suite,
  extra?: (url: string) => Response,
) {
  const item = pr(1);
  Object.assign(item.commits.nodes[0]!.commit.statusCheckRollup.contexts, {
    nodes,
    pageInfo: { hasNextPage: truncated },
  });
  let reads = 0;
  const report = await sample("secret", async (url, init) => {
    if (init?.method === "POST") {
      assert.match(String(init.body), /targetUrl/);
      if (String(init.body).includes("checkSuites"))
        return Response.json({ data: { repository: { id, p0: item } } });
      return Response.json(response([item]));
    }
    if (String(url).endsWith("/branches/main"))
      return Response.json({
        protected: true,
        commit: { sha: "b".repeat(40) },
        protection: {
          required_status_checks: {
            checks: [{ context: rpm.context, app_id: 15368 }],
          },
        },
      });
    if (String(url).includes("/check-suites/")) {
      assert.equal(
        url,
        "https://api.github.com/repos/rsturla/eternal-os/check-suites/456/check-runs?filter=all&per_page=100",
      );
      assert.equal(init?.method, "GET");
      assert.equal(init.redirect, "manual");
      return Response.json(jobs);
    }
    if (extra && !String(url).endsWith("/actions/runs/123")) {
      assert.equal(init?.method, "GET");
      assert.equal(init.redirect, "manual");
      return extra(String(url));
    }
    assert.equal(
      url,
      "https://api.github.com/repos/rsturla/eternal-os/actions/runs/123",
    );
    assert.equal(init?.redirect, "manual");
    reads++;
    return result instanceof Response ? result : Response.json(result);
  });
  const row = report.rows[0]!;
  const info = row.rpmTransaction;
  return { row, reads, job: info && "job" in info ? info.job : undefined };
}
test("a matching workflow run explains a classic status without satisfying the app pin", async () => {
  const { row, reads } = await trial([rpm]);
  assert.equal(reads, 1);
  assert.deepEqual(row.rpmTransaction, {
    source: "correlated",
    job: "exported",
    run: 123,
    state: "SUCCESS",
    event: "workflow_dispatch",
    phase: "completed",
    conclusion: "success",
  });
  assert.equal(row.review, "approved");
  assert.equal(row.checks, "unavailable");
  assert.equal(row.wouldPass, false);
  assert.deepEqual(row.missingEvidence, [rpm.context]);
});
test("ambiguous, truncated and spoofed statuses never trigger workflow reads", async () => {
  for (const nodes of [
    [rpm, rpm],
    [{ ...rpm, creator: { ...rpm.creator, id: "other" } }],
    [{ ...rpm, targetUrl: rpm.targetUrl + "?token=secret" }],
    [{ ...rpm, targetUrl: "https://attacker.invalid/123" }],
  ]) {
    const { row, reads } = await trial(nodes);
    assert.equal(reads, 0);
    assert.doesNotMatch(JSON.stringify(row), /secret|attacker/);
  }
  assert.equal((await trial([rpm], run, true)).reads, 0);
});
test("correlation pins run, repository, workflow, trigger and exact head", async () => {
  for (const change of [
    { id: 124 },
    { workflow_id: 1 },
    { repository: { node_id: "other" } },
    { path: "other.yml" },
    { event: "push" },
    { head_sha: "c".repeat(40) },
  ]) {
    assert.equal(
      (await trial([rpm], { ...run, ...change })).row.rpmTransaction?.source,
      "mismatch",
    );
  }
  await assert.rejects(
    trial([rpm], new Response(null, { status: 302 })),
    /GitHub read failed/,
  );
});

test("export evidence requires one complete app-owned job on the exact run", async () => {
  for (const changed of [
    { app: { id: 42 } },
    { check_suite: { id: 12 } },
    { head_sha: "b".repeat(40) },
    { details_url: rpm.targetUrl + "/job/99" },
    { conclusion: "skipped" },
    { status: "queued" },
  ]) {
    const { job } = await trial([rpm], run, false, {
      ...suite,
      check_runs: [{ ...exported, ...changed }, reporter],
    });
    assert.notEqual(job, "exported");
  }
  for (const jobs of [
    { ...suite, total_count: 101 },
    { total_count: 3, check_runs: [exported, reporter, exported] },
  ]) {
    assert.notEqual((await trial([rpm], run, false, jobs)).job, "exported");
  }
  assert.equal(
    (await trial([rpm], { ...run, run_attempt: 2 })).job,
    "incomplete",
  );
});
test("dispatch and successful failure reporting are distinct from export", async () => {
  const dispatch = await trial(
    [{ ...rpm, description: "No RPM changes" }],
    { ...run, event: "pull_request" },
    false,
    {
      total_count: 1,
      check_runs: [
        { ...exported, name: "Start RPM transaction / Dispatch verified plan" },
      ],
    },
  );
  assert.equal(dispatch.job, "dispatch-only");
  const failed = await trial(
    [{ ...rpm, state: "FAILURE", description: "RPM transaction failed" }],
    { ...run, conclusion: "failure" },
    false,
    {
      ...suite,
      check_runs: [
        { ...exported, conclusion: "skipped" },
        { ...reporter, conclusion: "success" },
      ],
    },
  );
  assert.equal(failed.job, "failure-reported");
  assert.equal(failed.row.wouldPass, false);
});

function emptyCase() {
  const base = "b".repeat(40);
  const repo = { id: 1449535699 };
  const pull = {
    number: 1,
    head: { repo, sha: head },
    base: { repo, sha: base, ref: "main" },
  };
  const plan = {
    ...exported,
    name: "Plan RPM transaction / Resolve dependency closure",
  };
  const start = {
    ...reporter,
    name: "Start RPM transaction / Dispatch verified plan",
    conclusion: "success",
  };
  const steps = (success: string, ...skip: string[]) =>
    [success, ...skip].map((name, i) => ({
      name,
      conclusion: i ? "skipped" : "success",
    }));
  const jobs = [
    {
      ...plan,
      steps: steps(
        "Check for an empty RPM selection",
        "Restore previous candidates",
        "Plan dependency closure",
        "Upload transaction checkpoint",
      ),
    },
    {
      ...start,
      steps: steps(
        "Confirm empty or previously accepted transaction",
        "Download the planned transaction",
        "Dispatch first dependency wave",
      ),
    },
  ].map((j) => ({ ...j, run_id: 123, run_attempt: 1 }));
  const diff = {
    sha: head,
    parents: [{ sha: base }],
    files: [{ filename: "docs/test.md", status: "modified" }],
  };
  const page = { total_count: 2, jobs };
  const headers = new Headers();
  const reads: string[] = [];
  const sampleEmpty = () =>
    trial(
      [{ ...rpm, description: "No RPM changes" }],
      { ...run, event: "pull_request", pull_requests: [pull] },
      false,
      { total_count: 2, check_runs: [plan, start] },
      (url) => {
        reads.push(url);
        if (
          url ===
          "https://api.github.com/repos/rsturla/eternal-os/actions/runs/123/attempts/1/jobs?per_page=100"
        )
          return Response.json(page);
        assert.equal(
          url,
          "https://api.github.com/repos/rsturla/eternal-os/commits/" +
            head +
            "?per_page=100",
        );
        return Response.json(diff, { headers });
      },
    );
  return { sampleEmpty, pull, page, diff, headers, reads };
}

test("empty documentation selection needs both exact app jobs and a direct-child diff", async () => {
  const t = emptyCase();
  const { job, row } = await t.sampleEmpty();
  assert.equal(job, "empty-docs");
  assert.equal(t.reads.length, 2);
  assert.equal(row.wouldPass, false);
  assert.equal(row.checks, "unavailable");
  t.diff.files.push({ filename: "packages/foo/package.yaml", status: "added" });
  assert.equal((await t.sampleEmpty()).job, "empty-preflight");
});
test("superseded bases, reused plans, reruns and incomplete job pages cannot establish empty selection", async () => {
  const t = emptyCase();
  t.pull.base.sha = head;
  assert.equal((await t.sampleEmpty()).job, "mismatch");
  assert.equal(t.reads.length, 0);
  for (const tweak of [
    (j: typeof t.page.jobs) => j[0]!.id++,
    (j: typeof t.page.jobs) => j[1]!.run_attempt++,
    (j: typeof t.page.jobs) => (j[0]!.steps[2]!.conclusion = "success"),
    (j: typeof t.page.jobs) => j[1]!.steps.pop(),
    (j: typeof t.page.jobs) => j[0]!.steps.push(j[0]!.steps[0]!),
    (j: typeof t.page.jobs) => j.pop(),
  ]) {
    const c = emptyCase();
    tweak(c.page.jobs);
    assert.ok(
      ["dispatch-only", "incomplete"].includes((await c.sampleEmpty()).job!),
    );
    assert.equal(c.reads.length, 1);
  }
});
test("paginated diffs, renames and wrong parents cannot establish documentation-only changes", async () => {
  const c = emptyCase();
  c.headers.set("link", '<https://example.com>; rel="next"');
  assert.equal((await c.sampleEmpty()).job, "incomplete");
  c.headers.delete("link");
  c.diff.files[0]!.status = "renamed";
  assert.equal((await c.sampleEmpty()).job, "incomplete");
  c.diff.files[0]!.status = "modified";
  c.diff.parents[0]!.sha = head;
  assert.equal((await c.sampleEmpty()).job, "incomplete");
});

test("selection compares work independently of CI success and cannot change admission", async () => {
  const { row } = await trial([rpm]);
  const match = compareSelection(row, (base, tip) => {
    assert.equal(base, row.base);
    assert.equal(tip, row.head);
    return ["demo"];
  });
  assert.deepEqual(match, {
    ...row,
    selection: { packages: ["demo"], observed: "wave", comparison: "agree" },
  });
  assert.deepEqual(
    compareSelection(row, () => []),
    {
      ...row,
      selection: { packages: [], observed: "wave", comparison: "differ" },
    },
  );
  assert.deepEqual(
    compareSelection(row, () => {
      throw new Error("no objects");
    }),
    { ...row, selection: { observed: "wave", comparison: "unavailable" } },
  );
  const draft = { ...row, exclusion: "draft" as const };
  assert.equal(
    compareSelection(draft, () => assert.fail()),
    draft,
  );
});

test("green reviews and checks do not qualify a stale base or a non-direct child", async () => {
  const stale = { ...pr(1), baseRefOid: "c".repeat(40) };
  const behind = pr(2);
  behind.commits.nodes[0]!.commit.parents.nodes[0]!.oid = "c".repeat(40);
  const merge = pr(3);
  merge.commits.nodes[0]!.commit.parents.nodes.push({ oid: "c".repeat(40) });
  const report = await sample("dummy", async (_, init) =>
    Response.json(
      init?.method === "GET" ? checks : response([stale, behind, merge, pr(4)]),
    ),
  );
  assert.deepEqual(
    report.rows.map((r) => [r.preparation, r.wouldPass]),
    [
      ["stale-base", false],
      ["needs-preparation", false],
      ["needs-preparation", false],
      ["direct-child", true],
    ],
  );
});
