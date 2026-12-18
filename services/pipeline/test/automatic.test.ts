import assert from "node:assert/strict";
import { test } from "node:test";
import { refreshBranch, requested, selectPrepared } from "../src/automatic.ts";
const head = "b".repeat(40),
  base = "a".repeat(40);
const record = { commit: base, unpublished: [], ready: { 3: { base, head } } };
const comment = {
  author: { __typename: "User", databaseId: 46304672 },
  authorAssociation: "MEMBER",
  body: "/land " + head,
  createdAt: new Date().toISOString(),
  lastEditedAt: null,
};
function reply(fields = {}, note = {}, extra = {}) {
  return async (url: Parameters<typeof fetch>[0], init?: RequestInit) => {
    assert.equal(url, "https://api.github.com/graphql");
    assert.equal(init?.redirect, "manual");
    const { query, variables } = JSON.parse(String(init?.body));
    assert.deepEqual(variables, { pr: 3 });
    assert.match(query, /baseRef\{target\{oid\}\}/);
    return Response.json({
      data: {
        repository: {
          id: "R_kgDOVmYo0w",
          pullRequest: {
            number: 3,
            state: "OPEN",
            isDraft: false,
            baseRefName: "main",
            baseRef: { target: { oid: base } },
            headRefOid: head,
            mergeQueueEntry: null,
            autoMergeRequest: null,
            comments: { nodes: [{ ...comment, ...note }] },
            ...fields,
          },
        },
      },
      ...extra,
    });
  };
}
test("only the latest unedited maintainer command on the exact open PR permits admission", async () => {
  const check = (fields = {}, note = {}, extra = {}) =>
    requested("test", 3, head, base, reply(fields, note, extra));
  assert.equal(await check(), true);
  for (const fields of [
    { number: 4 },
    { state: "CLOSED" },
    { isDraft: true },
    { baseRefName: "dev" },
    { baseRef: { target: { oid: head } } },
    { baseRef: null },
    { headRefOid: base },
    { mergeQueueEntry: { id: "1" } },
    { autoMergeRequest: {} },
    { comments: { nodes: [] } },
  ])
    assert.equal(await check(fields), false);
  for (const note of [
    { author: { __typename: "User", databaseId: 1 } },
    { authorAssociation: "NONE" },
    { lastEditedAt: comment.createdAt },
    { body: "/cancel" },
    { body: "/land " + base },
    { createdAt: new Date(Date.now() - 1800000).toISOString() },
    { createdAt: new Date(Date.now() + 60000).toISOString() },
  ])
    assert.equal(await check({}, note), false);
  assert.equal(await check({}, {}, { errors: [{}] }), false);
});
test("idle, stale and unpublished records skip credentials, and readiness grants no intent", async () => {
  for (const state of [
    { ...record, ready: {} },
    { ...record, commit: head },
    { ...record, unpublished: [{}] },
  ])
    assert.equal(
      await selectPrepared({ state }, "active", async () => assert.fail()),
      null,
    );
  assert.equal(
    await selectPrepared(
      { state: record },
      "active",
      async () => "test",
      reply({ comments: { nodes: [] } }),
    ),
    null,
  );
});

const branch = {
  id: "PR_3",
  headRefName: "feature/example",
  headRepository: { id: "R_kgDOVmYo0w" },
  headRef: { branchProtectionRule: null },
};
const target = {
  pr: 3,
  base,
  head,
  comment: "C_1",
  pullId: branch.id,
  branch: branch.headRefName,
};
const ancestor = "c".repeat(40);
function behind(fields = {}, comparison = {}): typeof fetch {
  return async (url, init) => {
    if (String(url).endsWith("/graphql"))
      return reply({ ...branch, ...fields }, { id: target.comment })(url, init);
    assert.equal(
      String(url),
      "https://api.github.com/repos/rsturla/eternal-os/compare/" +
        base +
        "..." +
        head,
    );
    return Response.json({
      status: "diverged",
      behind_by: 2,
      ahead_by: 1,
      total_commits: 1,
      merge_base_commit: { sha: ancestor },
      commits: [{ sha: head, parents: [{ sha: ancestor }] }],
      ...comparison,
    });
  };
}
test("only active mode can select a prepared, linear, same-repository branch for refresh", async () => {
  const select = (
    request: typeof fetch,
    mode: "active" | "observe" = "active",
  ) => selectPrepared({ state: record }, mode, async () => "test", request);
  assert.deepEqual(await select(behind()), { refresh: target });
  assert.deepEqual(await select(behind({ baseRefOid: ancestor })), {
    refresh: target,
  });
  assert.equal(
    await select(
      behind({ baseRefOid: base, baseRef: { target: { oid: ancestor } } }),
    ),
    null,
  );
  assert.equal(await select(behind(), "observe"), null);
  for (const fields of [
    { headRepository: { id: "other" } },
    { headRefName: "main" },
    { headRefName: "ci/rebuild/42" },
    { headRefName: "gh-readonly-queue/main" },
    { headRefName: "release/v1" },
    { autoMergeRequest: {} },
    { mergeQueueEntry: {} },
  ]) {
    assert.equal(await select(behind(fields)), null);
  }
  for (const edit of [
    { behind_by: 0 },
    { total_commits: 2 },
    { commits: [{ sha: head, parents: [{ sha: ancestor }, { sha: base }] }] },
  ])
    await assert.rejects(select(behind({}, edit)));
});
test("a fresh exact command authorizes one expected-head rebase and never a merge", async () => {
  for (const outcome of ["ok", "error", "lost"]) {
    let calls = 0;
    const result = refreshBranch(target, "write", async (url, init) => {
      assert.equal(url, "https://api.github.com/graphql");
      assert.equal(init?.redirect, "manual");
      const body = JSON.parse(String(init?.body));
      if (++calls === 1) return behind()(url, init);
      assert.match(body.query, /updatePullRequestBranch/);
      assert.deepEqual(body.variables, {
        input: {
          pullRequestId: "PR_3",
          expectedHeadOid: head,
          updateMethod: "REBASE",
          clientMutationId: "C_1",
        },
      });
      if (outcome === "lost") throw Error("lost");
      return Response.json(
        outcome === "error"
          ? { errors: [{}] }
          : {
              data: {
                updatePullRequestBranch: {
                  clientMutationId: "C_1",
                  pullRequest: { id: "PR_3" },
                },
              },
            },
      );
    });
    if (outcome === "ok") await result;
    else await assert.rejects(result);
    assert.equal(calls, 2);
  }
});
test("withdrawn or changed commands and moved branches stop before the mutation", async () => {
  for (const fields of [
    { headRefOid: base },
    { baseRef: { target: { oid: head } } },
    { baseRef: null },
    { headRef: null },
    { headRef: { branchProtectionRule: { id: "rule" } } },
    { id: "other" },
    { headRefName: "new" },
    { comments: { nodes: [{ ...comment, id: "other" }] } },
    { comments: { nodes: [] } },
  ]) {
    let calls = 0;
    await assert.rejects(
      refreshBranch(target, "test", async (...args) => {
        calls++;
        return behind(fields)(...args);
      }),
      /stale rebase/,
    );
    assert.equal(calls, 1);
  }
});

const activity = {
  ref: "refs/heads/feature/example",
  activity_type: "push",
  after: head,
  timestamp: new Date(Date.parse(comment.createdAt) - 1000).toISOString(),
};
function bare(
  events: unknown,
  fields = {},
  note = {},
  status = 200,
): typeof fetch {
  return async (url, init) => {
    if (String(url).endsWith("/graphql"))
      return reply(
        { ...branch, ...fields },
        { id: target.comment, body: "/land", ...note },
      )(url, init);
    assert.equal(
      String(url),
      "https://api.github.com/repos/rsturla/eternal-os/activity?ref=refs%2Fheads%2Ffeature%2Fexample&direction=desc&per_page=1",
    );
    assert.equal(init?.redirect, "manual");
    assert.equal(
      new Headers(init?.headers).get("authorization"),
      "Bearer test",
    );
    assert.ok(init?.signal);
    return Response.json(events, { status });
  };
}
test("bare /land requires a matching branch update strictly before the comment", async () => {
  const check = (request: typeof fetch) =>
    requested("test", 3, head, base, request);
  for (const activity_type of ["branch_creation", "push", "force_push"]) {
    assert.equal(await check(bare([{ ...activity, activity_type }])), true);
  }
  for (const events of [
    [],
    null,
    [activity, activity],
    [{}],
    [{ ...activity, after: base }],
    [{ ...activity, ref: "refs/heads/elsewhere" }],
    [{ ...activity, activity_type: "branch_deletion" }],
    [{ ...activity, timestamp: comment.createdAt }],
    [
      {
        ...activity,
        timestamp: new Date(Date.parse(comment.createdAt) + 1000).toISOString(),
      },
    ],
  ]) {
    assert.equal(await check(bare(events)), false);
  }
  for (const fields of [
    { headRepository: null },
    { headRepository: { id: "other" } },
    { headRefName: "../main" },
    { headRefOid: base },
  ])
    assert.equal(await check(bare([activity], fields)), false);
  for (const note of [
    { body: "/land " },
    { body: "/land\nplease" },
    { lastEditedAt: comment.createdAt },
    { authorAssociation: "NONE" },
    { author: { __typename: "User", databaseId: 42 } },
  ])
    assert.equal(await check(bare([activity], {}, note)), false);
  for (const status of [302, 403, 503])
    assert.equal(await check(bare([activity], {}, {}, status)), false);
  assert.equal(
    await check(async (url, init) => {
      if (String(url).endsWith("/graphql")) return bare([activity])(url, init);
      throw Error("offline");
    }),
    false,
  );
});

test("a bare refresh cannot carry over to the rewritten head", async () => {
  const request: typeof fetch = async (url, init) =>
    String(url).includes("/compare/")
      ? behind()(url, init)
      : bare([activity])(url, init);
  assert.deepEqual(
    await selectPrepared(
      { state: record },
      "active",
      async () => "test",
      request,
    ),
    { refresh: target },
  );
  let mutations = 0;
  await refreshBranch(target, "test", async (url, init) => {
    if (String(init?.body).includes("mutation(")) {
      mutations++;
      const { variables } = JSON.parse(String(init?.body));
      assert.equal(variables.input.expectedHeadOid, head);
      return Response.json({
        data: {
          updatePullRequestBranch: {
            clientMutationId: target.comment,
            pullRequest: { id: branch.id },
          },
        },
      });
    }
    return request(url, init);
  });
  assert.equal(mutations, 1);
  const rewritten = {
    ...activity,
    after: ancestor,
    activity_type: "force_push",
    timestamp: new Date(Date.parse(comment.createdAt) + 1000).toISOString(),
  };
  assert.equal(
    await requested(
      "test",
      3,
      ancestor,
      base,
      bare([rewritten], { headRefOid: ancestor }),
    ),
    false,
  );
  await assert.rejects(
    refreshBranch(target, "test", bare([rewritten])),
    /stale rebase/,
  );
});
