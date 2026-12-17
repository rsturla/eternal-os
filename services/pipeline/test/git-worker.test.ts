import assert from "node:assert/strict";
import { test } from "node:test";
import type { Intent, Result } from "../src/git-contract.ts";

const secret = "a".repeat(64);
const head = "c".repeat(40);
const parent = "a".repeat(40);
const tip = "b".repeat(40);
const sendBefore = Date.now() + 60_000;
const intent: Intent & { sendBefore: number } = {
  attempt: 1,
  parent,
  tip,
  sendBefore,
};

import { gitWorker } from "../src/git-worker.ts";

const gitCalls: unknown[] = [];
const fakeGit = {
  read: () => Promise.resolve(tip),
  push: async (pushed: Intent): Promise<Result> => {
    gitCalls.push(pushed);
    return "accepted";
  },
};
const makeGit = () => fakeGit;

function environment(expiresAt = sendBefore + 1) {
  return {
    GIT_SECRET: secret,
    GITHUB_REPOSITORY: "owner/repo",
    GITHUB_BRANCH: "main",
    GITHUB_REPOSITORY_NODE_ID: "R_exact",
    GITHUB_INSTALLATION_TOKEN: "test-token",
    GITHUB_INSTALLATION_TOKEN_EXPIRES_AT: String(expiresAt),
    REQUIRED_CHECKS: JSON.stringify([{ name: "build", appId: 12345 }]),
  };
}

function request(path: string, init: RequestInit = {}) {
  return new Request("http://git.internal" + path, {
    method: "POST",
    ...init,
    headers: { Authorization: `Bearer ${secret}`, ...init.headers },
  });
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

function pullRequest() {
  return {
    state: "OPEN",
    isDraft: false,
    baseRefName: "main",
    headRefOid: head,
    reviewDecision: "APPROVED",
    author: { login: "author" },
    latestOpinionatedReviews: {
      pageInfo: { hasNextPage: false },
      nodes: [
        {
          state: "APPROVED",
          commit: { oid: head },
          author: { __typename: "User", login: "reviewer" },
        },
      ],
    },
    commits: {
      nodes: [
        {
          commit: {
            oid: head,
            statusCheckRollup: {
              contexts: {
                pageInfo: { hasNextPage: false },
                nodes: [
                  {
                    __typename: "CheckRun",
                    name: "build",
                    status: "COMPLETED",
                    conclusion: "SUCCESS",
                    checkSuite: { app: { databaseId: 12345 } },
                  },
                ],
              },
            },
          },
        },
      ],
    },
  };
}

function approvalResponse(repositoryId: string) {
  return json({
    data: { repository: { id: repositoryId, p0: pullRequest() } },
  });
}

test("the private worker accepts only the exact bound origin and bearer", async () => {
  const handle = gitWorker(
    environment(),
    async () => {
      throw new Error("unexpected GitHub request");
    },
    makeGit,
  );
  assert.equal(
    (
      await handle(
        request("/read", {
          headers: { Authorization: `Bearer ${"b".repeat(64)}` },
        }),
      )
    ).status,
    401,
  );
  assert.equal(
    (
      await handle(
        new Request("https://git.internal/read", {
          method: "POST",
          headers: { Authorization: `Bearer ${secret}` },
        }),
      )
    ).status,
    404,
  );
  assert.equal((await handle(request("/read?x=1"))).status, 404);
  assert.equal((await handle(request("/public"))).status, 404);
  assert.equal(await (await handle(request("/read"))).json(), tip);
});

test("an unavailable approval does not dispatch the push", async () => {
  const handle = gitWorker(environment(), async () => json({}, 500), makeGit);
  const reply = await handle(
    request("/push", {
      body: JSON.stringify({ ...intent, heads: [{ pr: 101, head }] }),
    }),
  );
  assert.equal(await reply.json(), "unavailable");
  assert.deepEqual(gitCalls, []);
});

test("approval evidence must identify the configured repository node", async () => {
  const body = JSON.stringify({
    ...intent,
    heads: [{ pr: 101, head }],
  });
  const mismatch = gitWorker(
    environment(),
    async () => approvalResponse("R_other"),
    makeGit,
  );
  assert.equal(
    await (await mismatch(request("/push", { body }))).json(),
    "unavailable",
  );

  gitCalls.length = 0;
  const exact = gitWorker(
    environment(),
    async () => approvalResponse("R_exact"),
    makeGit,
  );
  assert.equal(
    await (await exact(request("/push", { body }))).json(),
    "accepted",
  );
  assert.equal(gitCalls.length, 1);
});

test("workerd checks approvals, sends one mutation and reads back the exact branch", async (t) => {
  const { build } = await import("esbuild");
  const { Miniflare, convertV4MiniflareOptions } = await import("miniflare");
  const bundle = await build({
    entryPoints: ["src/git-worker.ts"],
    bundle: true,
    write: false,
    format: "esm",
    platform: "browser",
  });
  const calls: string[] = [];
  const mf = new Miniflare(
    convertV4MiniflareOptions({
      workers: [
        {
          name: "git",
          modules: true,
          script: bundle.outputFiles[0]!.text,
          compatibilityDate: "2026-06-01",
          bindings: environment(Date.now() + 60000),
          outboundService: async (req) => {
            assert.equal(req.url, "https://api.github.com/graphql");
            const { query, variables } = (await req.json()) as {
              query: string;
              variables: { input?: { clientMutationId: string } };
            };
            if (query.includes("pullRequest(")) {
              calls.push("approve");
              assert.match(query, /\{ id p0:/);
              return approvalResponse("R_exact");
            }
            if (variables.input) {
              calls.push("push");
              return json({
                data: {
                  updateRefs: {
                    clientMutationId: variables.input.clientMutationId,
                  },
                },
              });
            }
            calls.push("read");
            assert.match(query, /prefix/);
            return json({
              data: {
                node: {
                  ref: {
                    prefix: "refs/heads/",
                    name: "main",
                    target: { oid: tip },
                  },
                },
              },
            });
          },
        },
      ],
    }),
  );
  t.after(() => mf.dispose());
  const post = (path: string, body: unknown) =>
    mf.dispatchFetch("http://git.internal/" + path, {
      method: "POST",
      headers: { authorization: "Bearer " + secret },
      body: JSON.stringify(body),
    });
  const heads = [{ pr: 101, head }];
  assert.equal(
    await (
      await post("push", { ...intent, sendBefore: Date.now() + 2000, heads })
    ).json(),
    "accepted",
  );
  assert.equal(await (await post("read", {})).json(), tip);
  assert.equal(await (await post("verify", { heads })).json(), "approved");
  assert.deepEqual(calls, ["approve", "push", "read", "approve"]);
});

test("oversized requests and expired tokens cannot reach GitHub", async () => {
  let requests = 0;
  const handle = gitWorker(environment(Date.now() - 1), async () => {
    requests++;
    return json({}, 500);
  });
  const oversized = await handle(request("/push", { body: "a".repeat(16385) }));
  assert.equal(oversized.status, 413);
  const body = JSON.stringify({
    ...intent,
    sendBefore: Date.now() + 2000,
    heads: [{ pr: 101, head }],
  });
  assert.equal(
    await (await handle(request("/push", { body }))).json(),
    "unavailable",
  );
  assert.equal(requests, 0);
});
