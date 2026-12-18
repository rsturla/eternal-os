import { selectPrepared } from "../src/automatic.ts";
import { test } from "node:test";
import assert from "node:assert/strict";
import { rpmCheck, rpmRepository, rpmVerdict } from "../src/rpm-workflow.ts";
import {
  checkApprovals,
  checkVerdict,
  githubRpmRun,
} from "../src/approvals.ts";

const head = "f".repeat(40);
const complete = { hasNextPage: false };
const classic = {
  __typename: "StatusContext",
  context: rpmCheck.name,
  state: "SUCCESS",
  description: "RPM closure and acceptance passed",
  targetUrl: "https://github.com/rsturla/eternal-os/actions/runs/123",
  creator: { __typename: "Bot", id: "MDM6Qm90NDE4OTgyODI=" },
};
function job(name: string, success: string[], skipped: string[] = []) {
  return {
    pageInfo: complete,
    nodes: [
      {
        name,
        status: "COMPLETED",
        conclusion: "SUCCESS",
        steps: {
          pageInfo: complete,
          nodes: [...success, ...skipped].map((name) => ({
            name,
            status: "COMPLETED",
            conclusion: success.includes(name) ? "SUCCESS" : "SKIPPED",
          })),
        },
      },
    ],
  };
}
const run = {
  app: { databaseId: 15368 },
  status: "COMPLETED",
  conclusion: "SUCCESS",
  commit: { oid: head },
  matchingPullRequests: { pageInfo: complete, nodes: [{ number: 9 }] },
  workflowRun: {
    databaseId: 123,
    event: "workflow_dispatch",
    runAttempt: 1,
    workflow: { databaseId: 410486119 },
  },
  publish: job("RPM wave / Export accepted transaction", [
    "Export verified source and accepted artifacts",
    "Pass the transaction status",
  ]),
};
const suites = { pageInfo: { hasPreviousPage: false }, nodes: [run] };
function verdict(overrides: object, context: object = classic) {
  return rpmVerdict(
    head,
    { ...suites, nodes: [{ ...run, ...overrides }] },
    [context],
    9,
  );
}
test("only a complete, uniquely linked Actions export can corroborate the status", () => {
  assert.equal(verdict({}), "approved");
  for (const patch of [
    { app: { databaseId: 7 } },
    { status: "PENDING" },
    { commit: { oid: "b".repeat(40) } },
    { conclusion: "FAILURE" },
    { matchingPullRequests: { pageInfo: complete, nodes: [{ number: 10 }] } },
    { publish: { ...run.publish, pageInfo: { hasNextPage: true } } },
    {
      publish: {
        ...run.publish,
        nodes: [...run.publish.nodes, ...run.publish.nodes],
      },
    },
    {
      publish: job("RPM wave / Export accepted transaction", [
        "Pass the transaction status",
      ]),
    },
  ])
    assert.equal(verdict(patch), "unavailable");
  for (const patch of [
    { databaseId: 124 },
    { workflow: { databaseId: 7 } },
    { event: "push" },
    { runAttempt: 2 },
  ])
    assert.equal(
      verdict({ workflowRun: { ...run.workflowRun, ...patch } }),
      "unavailable",
    );
  for (const patch of [
    { creator: { ...classic.creator, id: "spoof" } },
    { targetUrl: classic.targetUrl + "/job/7" },
    { state: "PENDING" },
    { description: "No RPM changes" },
  ])
    assert.equal(verdict({}, { ...classic, ...patch }), "unavailable");
  assert.equal(rpmVerdict(head, suites, [classic, classic], 9), "unavailable");
  assert.equal(
    rpmVerdict(
      head,
      { ...suites, pageInfo: { hasPreviousPage: true } },
      [classic],
      9,
    ),
    "unavailable",
  );
  assert.equal(
    rpmVerdict(
      head,
      {
        ...suites,
        nodes: [
          run,
          { ...run, workflowRun: { ...run.workflowRun, databaseId: 124 } },
        ],
      },
      [classic],
      9,
    ),
    "unavailable",
  );
});
test("empty selection requires preflight and confirmation with no actual dispatch", () => {
  const empty = { ...classic, description: "No RPM changes" };
  const selection = {
    workflowRun: { ...run.workflowRun, event: "pull_request" },
    plan: job(
      "Plan RPM transaction / Resolve dependency closure",
      ["Check for an empty RPM selection"],
      [
        "Restore previous candidates",
        "Plan dependency closure",
        "Upload transaction checkpoint",
      ],
    ),
    start: job(
      "Start RPM transaction / Dispatch verified plan",
      ["Confirm empty or previously accepted transaction"],
      ["Download the planned transaction", "Dispatch first dependency wave"],
    ),
  };
  assert.equal(verdict(selection, empty), "approved");
  assert.equal(verdict({ ...selection, plan: null }, empty), "unavailable");
  selection.start.nodes[0]!.steps.nodes[2]!.conclusion = "SUCCESS";
  assert.equal(verdict(selection, empty), "unavailable");
});
test("only a confirmed failure reporter yields a definitive rejection", () => {
  const failed = {
    ...classic,
    state: "FAILURE",
    description: "RPM transaction failed",
  };
  assert.equal(verdict({ conclusion: "FAILURE" }, failed), "unavailable");
  assert.equal(
    verdict(
      {
        conclusion: "FAILURE",
        failure: job("RPM wave / Report transaction failure", [
          "Fail the transaction status",
        ]),
      },
      failed,
    ),
    "rejected",
  );
});
test("workflow policy is explicit, scoped and still requires review and other checks", async () => {
  const pr = {
    state: "OPEN",
    baseRefName: "main",
    isDraft: false,
    author: { login: "author" },
    headRefOid: head,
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
      nodes: [
        {
          commit: {
            oid: head,
            checkSuites: suites,
            statusCheckRollup: {
              contexts: { pageInfo: complete, nodes: [classic] },
            },
          },
        },
      ],
    },
  };
  const config = {
    repository: "rsturla/eternal-os",
    repositoryId: rpmRepository,
    branch: "main",
    token: "dummy",
    requiredChecks: [rpmCheck],
  };
  const heads = [{ pr: 9, head, rpmRun: 123 }];
  const request: typeof fetch = async (_, init) => {
    assert.match(String(init?.body), /checkSuites/);
    return Response.json({
      data: { repository: { id: rpmRepository, p0: pr } },
    });
  };
  const base = "a".repeat(40),
    ancestor = "c".repeat(40),
    tip = "d".repeat(40);
  const now = Date.now();
  const selected = await selectPrepared(
    {
      state: {
        commit: base,
        unpublished: [],
        ready: { 9: { head, base, landing: [tip] } },
      },
    },
    "active",
    async () => "dummy",
    async (url, init) => {
      const path = String(url);
      if (path.includes("/activity?"))
        return Response.json([
          {
            ref: "refs/heads/feature",
            after: head,
            timestamp: new Date(now - 2000).toISOString(),
            activity_type: "push",
          },
        ]);
      if (path.includes("/compare/"))
        return Response.json({
          status: "diverged",
          behind_by: 3,
          ahead_by: 1,
          total_commits: 1,
          merge_base_commit: { sha: ancestor },
          commits: [{ sha: head, parents: [{ sha: ancestor }] }],
        });
      if (String(init?.body).includes("checkSuites")) return request(url, init);
      return Response.json({
        data: {
          repository: {
            id: rpmRepository,
            pullRequest: {
              ...pr,
              number: 9,
              headRepository: { id: rpmRepository },
              headRefName: "feature",
              baseRef: { target: { oid: base } },
              mergeQueueEntry: null,
              autoMergeRequest: null,
              comments: {
                nodes: [
                  {
                    author: { __typename: "User", databaseId: 46304672 },
                    authorAssociation: "MEMBER",
                    body: "/land",
                    createdAt: new Date(now - 1000).toISOString(),
                    lastEditedAt: null,
                  },
                ],
              },
            },
          },
        },
      });
    },
  );
  assert.deepEqual(selected, {
    pr: 9,
    head,
    base,
    commits: [tip],
    rpmRun: 123,
  });
  const resolve = githubRpmRun("dummy", request);
  assert.equal(await resolve(9, head), 123);
  await assert.rejects(resolve(10, head), /unverified/);
  await assert.rejects(resolve(9, "a".repeat(40)), /stale/);
  const deadline = Date.now() + 5000;
  assert.equal(
    checkVerdict([{ name: rpmCheck.name, appId: 15368 }], head, pr),
    "unavailable",
  );
  assert.equal(
    await checkApprovals(config, heads, deadline, request),
    "approved",
  );
  assert.equal(
    await checkApprovals(
      { ...config, requiredChecks: [rpmCheck, { name: "Other", appId: 42 }] },
      heads,
      deadline,
      request,
    ),
    "unavailable",
  );
  await assert.rejects(
    checkApprovals(
      { ...config, repositoryId: "other" },
      heads,
      deadline,
      request,
    ),
    /target/,
  );
  assert.equal(
    await checkApprovals(config, [...heads, ...heads], deadline, request),
    "unavailable",
  );
  assert.equal(
    await checkApprovals(config, [{ pr: 9, head }], deadline, request),
    "unavailable",
  );
  const association = run.matchingPullRequests;
  const confirm = async (rpmRun = 123) =>
    checkApprovals(
      config,
      [{ pr: 9, head, rpmRun }],
      deadline,
      request,
      "confirmation",
    );
  try {
    run.matchingPullRequests = { pageInfo: complete, nodes: [] };
    assert.equal(
      await checkApprovals(config, heads, deadline, request),
      "unavailable",
    );
    assert.equal(await confirm(), "unavailable");
    await assert.rejects(resolve(9, head), /unverified/);
    pr.state = "MERGED";
    assert.equal(await confirm(), "approved");
    assert.equal(await confirm(124), "unavailable");
    assert.equal(
      await checkApprovals(config, heads, deadline, request),
      "rejected",
    );
    run.matchingPullRequests = { pageInfo: { hasNextPage: true }, nodes: [] };
    assert.equal(await confirm(), "unavailable");
    run.matchingPullRequests = { pageInfo: complete, nodes: [{ number: 10 }] };
    assert.equal(await confirm(), "unavailable");
  } finally {
    run.matchingPullRequests = association;
    pr.state = "OPEN";
  }
  pr.reviewDecision = "REVIEW_REQUIRED";
  assert.equal(
    await checkApprovals(config, heads, deadline, request),
    "rejected",
  );
});
