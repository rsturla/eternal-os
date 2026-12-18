import assert from "node:assert/strict";
import { test } from "node:test";
import { requested, selectPrepared } from "../src/automatic.ts";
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
const ancestor = "c".repeat(40);
function behind(fields = {}, comparison = {}): typeof fetch {
  return async (url, init) => {
    if (String(url).endsWith("/graphql"))
      return reply({ ...branch, ...fields }, { id: "C_1" })(url, init);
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
        { id: "C_1", body: "/land", ...note },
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

test("behind heads never trigger a branch mutation or use head-only evidence", async () => {
  const select = (fields = {}, landing?: string[]) =>
    selectPrepared(
      { state: { ...record, ready: { 3: { head, base, landing } } } },
      "active",
      async () => "test",
      behind(fields),
    );
  assert.equal(await select(), null);
  for (const fields of [
    { headRepository: { id: "other" } },
    { headRefName: "ci/rebuild/3" },
    { headRefName: "main" },
    { headRefName: "release/example" },
    { headRefName: "gh-readonly-queue/main" },
    { baseRef: { target: { oid: ancestor } } },
    { headRefOid: ancestor },
  ])
    assert.equal(await select(fields, ["d".repeat(40)]), null);
  assert.equal(await select({}, [base, head]), null);
  await assert.rejects(
    selectPrepared(
      { state: record },
      "active",
      async () => "test",
      behind({}, { total_commits: 2 }),
    ),
  );
});
