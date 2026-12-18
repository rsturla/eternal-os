import assert from "node:assert/strict";
import { test } from "node:test";
import { approvalProbe } from "./approval-probe.ts";
import { GraphqlGit, READ_QUERY } from "../src/graphql-git.ts";
import { buildQuery } from "../src/approvals.ts";

const endpoint = "https://api.github.com/graphql";
test("only the exact read documents reach GitHub", async () => {
  const calls: string[] = [];
  const probe = approvalProbe("host", async (url, init) => {
    assert.equal(url, endpoint);
    assert.equal(init?.redirect, "manual");
    assert.equal(
      new Headers(init?.headers).get("Authorization"),
      "Bearer host",
    );
    calls.push(JSON.parse(String(init?.body)).query);
    return Response.json({});
  });
  const send = (query: string, url = endpoint) =>
    probe.github(
      new Request(url, { method: "POST", body: JSON.stringify({ query }) }),
    );
  await send(READ_QUERY);
  await send(buildQuery(1));
  assert.equal((await send(READ_QUERY, "https://other.invalid")).status, 403);
  assert.equal((await send(READ_QUERY + " mutation Other {x}")).status, 403);
  const git = new GraphqlGit(
    {
      repositoryId: "R_fixture",
      branch: "main",
      token: "dummy",
      expiresAt: Date.now() + 60000,
    },
    (url, init) => probe.github(new Request(url, init)),
  );
  assert.equal(
    await git.push({
      parent: "1".repeat(40),
      tip: "2".repeat(40),
      attempt: 1,
      sendBefore: Date.now() + 2000,
    }),
    "unknown",
  );
  assert.deepEqual(calls, [READ_QUERY, buildQuery(1)]);
  assert.deepEqual(probe.counts, { branches: 1, approvals: 1, blocked: 3 });
});
