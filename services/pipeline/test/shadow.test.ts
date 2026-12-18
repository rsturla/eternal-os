import assert from "node:assert/strict";
import { test } from "node:test";
import { sample } from "../src/shadow.ts";

const id = "R_kgDOVmYo0w";
const head = "a".repeat(40);
const checks = {
  protected: true,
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
  state: "SUCCESS",
  creator: { __typename: "Bot", id: "MDM6Qm90NDE4OTgyODI=" },
  targetUrl: "https://github.com/rsturla/eternal-os/actions/runs/123",
};
const run = {
  id: 123,
  repository: { node_id: id },
  head_sha: head,
  path: ".github/workflows/ci.yml",
  event: "workflow_dispatch",
  status: "completed",
  conclusion: "success",
};
async function trial(
  nodes: unknown[],
  result: unknown = run,
  truncated = false,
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
      return Response.json(response([item]));
    }
    if (String(url).endsWith("/branches/main"))
      return Response.json({
        protected: true,
        protection: {
          required_status_checks: {
            checks: [{ context: rpm.context, app_id: 15368 }],
          },
        },
      });
    assert.equal(
      url,
      "https://api.github.com/repos/rsturla/eternal-os/actions/runs/123",
    );
    assert.equal(init?.redirect, "manual");
    reads++;
    return result instanceof Response ? result : Response.json(result);
  });
  return { row: report.rows[0]!, reads };
}
test("a matching workflow run explains a classic status without satisfying the app pin", async () => {
  const { row, reads } = await trial([rpm]);
  assert.equal(reads, 1);
  assert.deepEqual(row.rpmTransaction, {
    source: "correlated",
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
