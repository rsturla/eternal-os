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
    assert.deepEqual(JSON.parse(String(init?.body)).variables, { pr: 3 });
    return Response.json({
      data: {
        repository: {
          id: "R_kgDOVmYo0w",
          pullRequest: {
            number: 3,
            state: "OPEN",
            isDraft: false,
            baseRefName: "main",
            baseRefOid: base,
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
    { baseRefOid: head },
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
