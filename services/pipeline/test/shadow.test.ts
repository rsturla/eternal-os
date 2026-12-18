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
