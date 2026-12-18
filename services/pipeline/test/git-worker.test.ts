import { readFileSync } from "node:fs";
import { productionChecks } from "../src/approvals.ts";
import assert from "node:assert/strict";
import { createVerify, generateKeyPairSync } from "node:crypto";
import { test } from "node:test";
import type { Intent, Result } from "../src/git-contract.ts";
import type { InstallationToken } from "../src/github-app.ts";
import {
  gitWorker,
  parseGitWorkerConfig,
  type GitWorkerEnv,
} from "../src/git-worker.ts";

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

const { privateKey, publicKey } = generateKeyPairSync("rsa", {
  modulusLength: 2048,
  publicKeyEncoding: { type: "spki", format: "pem" },
  privateKeyEncoding: { type: "pkcs8", format: "pem" },
});

const gitCalls: unknown[] = [];
const gitCredentials: InstallationToken[] = [];
const fakeGit = {
  read: () => Promise.resolve(tip),
  push: async (pushed: Intent): Promise<Result> => {
    gitCalls.push(pushed);
    return "accepted";
  },
};
const makeGit = (credential: InstallationToken) => {
  gitCredentials.push(credential);
  return fakeGit;
};

function token(
  value = "test-token",
  expiresAt = sendBefore + 60_000,
): InstallationToken {
  return { token: value, expiresAt };
}

function environment(): GitWorkerEnv {
  return {
    GIT_SECRET: secret,
    GITHUB_REPOSITORY: "owner/repo",
    GITHUB_BRANCH: "main",
    GITHUB_REPOSITORY_NODE_ID: "R_exact",
    GITHUB_APP_CLIENT_ID: "Iv1.testclient",
    GITHUB_INSTALLATION_ID: "42",
    GITHUB_REPOSITORY_ID: "907",
    GITHUB_APP_PRIVATE_KEY: privateKey,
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
  let tokenRequests = 0;
  const handle = gitWorker(
    environment(),
    async () => {
      throw new Error("unexpected GitHub request");
    },
    makeGit,
    async () => {
      tokenRequests++;
      return token();
    },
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
  assert.equal(tokenRequests, 0);
  assert.equal(await (await handle(request("/read"))).json(), tip);
  assert.equal(tokenRequests, 1);
});

test("an unavailable approval does not dispatch the push", async () => {
  const handle = gitWorker(
    environment(),
    async () => json({}, 500),
    makeGit,
    async () => token(),
  );
  const reply = await handle(
    request("/push", {
      body: JSON.stringify({ ...intent, heads: [{ pr: 101, head }] }),
    }),
  );
  assert.equal(reply.status, 200);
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
    async () => token(),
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
    async () => token(),
  );
  assert.equal(
    await (await exact(request("/push", { body }))).json(),
    "accepted",
  );
  assert.equal(gitCalls.length, 1);
  assert.equal(gitCredentials.at(-1)?.token, "test-token");
});

test("a near-expiry token fails closed with the route-specific status", async () => {
  let tokenRequests = 0;
  const handle = gitWorker(
    environment(),
    async () => {
      throw new Error("unexpected GitHub request");
    },
    makeGit,
    async () => {
      tokenRequests++;
      return token("short", Date.now() + 30_000);
    },
  );
  const push = JSON.stringify({
    ...intent,
    sendBefore: Date.now() + 2000,
    heads: [{ pr: 101, head }],
  });
  assert.equal((await handle(request("/push", { body: push }))).status, 200);
  assert.equal((await handle(request("/read"))).status, 503);
  assert.equal(
    (
      await handle(
        request("/verify", { body: JSON.stringify([{ pr: 101, head }]) }),
      )
    ).status,
    503,
  );
  assert.equal(tokenRequests, 3);
});

test("a credential error does not leak or dispatch a mutation", async () => {
  let tokenRequests = 0;
  gitCalls.length = 0;
  const handle = gitWorker(
    environment(),
    async () => {
      throw new Error("unexpected GitHub request");
    },
    makeGit,
    async () => {
      tokenRequests++;
      throw new Error("credential unavailable");
    },
  );
  const push = JSON.stringify({
    ...intent,
    sendBefore: Date.now() + 2000,
    heads: [{ pr: 101, head }],
  });
  assert.equal(
    await (await handle(request("/push", { body: push }))).json(),
    "unavailable",
  );
  assert.equal(await (await handle(request("/read"))).json(), "unavailable");
  assert.equal(tokenRequests, 2);
  assert.deepEqual(gitCalls, []);
});

test("token issuance that consumes the dispatch budget preserves staged work", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: Date.now() });
  const deadline = Date.now() + 2000;
  let approvals = 0;
  const handle = gitWorker(
    environment(),
    async () => {
      approvals++;
      return approvalResponse("R_exact");
    },
    makeGit,
    async () => {
      t.mock.timers.tick(2000);
      return token();
    },
  );
  const response = await handle(
    request("/push", {
      body: JSON.stringify({
        ...intent,
        sendBefore: deadline,
        heads: [{ pr: 101, head }],
      }),
    }),
  );
  assert.equal(response.status, 200);
  assert.equal(await response.json(), "unavailable");
  assert.equal(approvals, 0);
});

test("invalid request policy and installation block dispatch", () => {
  assert.throws(() => gitWorker({ ...environment(), REQUIRED_CHECKS: "{" }));
  assert.throws(() =>
    gitWorker({ ...environment(), GITHUB_INSTALLATION_ID: "0" }),
  );
});

test("oversized requests and expired tokens cannot reach GitHub", async () => {
  let requests = 0;
  const handle = gitWorker(
    environment(),
    async () => {
      requests++;
      return json({}, 500);
    },
    undefined,
    async () => token("expired", Date.now() - 1),
  );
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

test("workerd requests one scoped token per operation and shares it through push", async (t) => {
  const { build } = await import("esbuild");
  const { Miniflare, convertV4MiniflareOptions } = await import("miniflare");
  const bundle = await build({
    entryPoints: ["src/git-worker.ts"],
    bundle: true,
    write: false,
    format: "esm",
    platform: "browser",
    external: ["cloudflare:workers", "node:crypto"],
  });
  const tokenExpiresAt = Date.now() + 60 * 60_000;
  const calls: string[] = [];

  async function verifyTokenRequest(request: Request) {
    assert.equal(request.method, "POST");
    assert.equal(
      request.url,
      "https://api.github.com/app/installations/42/access_tokens",
    );
    const [, jwt] = request.headers.get("Authorization")!.split(" ");
    const [header, claims, signature = ""] = jwt!.split(".");
    const decodedHeader = JSON.parse(
      Buffer.from(header, "base64url").toString(),
    );
    const decodedClaims = JSON.parse(
      Buffer.from(claims, "base64url").toString(),
    );
    assert.deepEqual(decodedHeader, { alg: "RS256", typ: "JWT" });
    assert.equal(decodedClaims.iss, "Iv1.testclient");
    assert.equal(decodedClaims.exp - decodedClaims.iat, 600);
    const verifier = createVerify("RSA-SHA256");
    verifier.update(`${header}.${claims}`);
    verifier.end();
    assert.equal(verifier.verify(publicKey, signature, "base64url"), true);
    const body = (await request.json()) as {
      repository_ids: number[];
      permissions: Record<string, string>;
    };
    assert.deepEqual(body.repository_ids, [907]);
    assert.deepEqual(body.permissions, {
      contents: "write",
      pull_requests: "read",
      checks: "read",
      statuses: "read",
    });
  }

  const mf = new Miniflare(
    convertV4MiniflareOptions({
      workers: [
        {
          name: "git",
          modules: true,
          script: bundle.outputFiles[0]!.text,
          compatibilityDate: "2026-06-01",
          compatibilityFlags: ["nodejs_compat"],
          bindings: {
            GIT_SECRET: secret,
            GITHUB_REPOSITORY: "owner/repo",
            GITHUB_BRANCH: "main",
            GITHUB_REPOSITORY_NODE_ID: "R_exact",
            GITHUB_APP_CLIENT_ID: "Iv1.testclient",
            GITHUB_INSTALLATION_ID: "42",
            GITHUB_REPOSITORY_ID: "907",
            GITHUB_APP_PRIVATE_KEY: privateKey,
            REQUIRED_CHECKS: JSON.stringify([{ name: "build", appId: 12345 }]),
          },
          outboundService: async (request: Request) => {
            if (
              request.url ===
              "https://api.github.com/app/installations/42/access_tokens"
            ) {
              calls.push("token");
              await verifyTokenRequest(request);
              return json(
                {
                  token: "ghs_request_token",
                  expires_at: new Date(tokenExpiresAt).toISOString(),
                },
                201,
              );
            }
            assert.equal(request.url, "https://api.github.com/graphql");
            assert.equal(
              request.headers.get("Authorization"),
              "Bearer ghs_request_token",
            );
            const { query, variables } = (await request.json()) as {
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
      body: JSON.stringify(body ?? null),
    });

  const heads = [{ pr: 101, head }];
  const pushed = await post("push", {
    ...intent,
    sendBefore: Date.now() + 2000,
    heads,
  });
  assert.equal(await pushed.json(), "accepted");
  assert.equal(await (await post("read", undefined)).json(), tip);
  assert.equal(await (await post("verify", { heads })).json(), "approved");
  assert.deepEqual(calls, [
    "token",
    "approve",
    "push",
    "token",
    "read",
    "token",
    "approve",
  ]);
});

test("the RPM workflow policy requires Actions read access", () => {
  const env = {
    ...environment(),
    REQUIRED_CHECKS: JSON.stringify([
      { name: "RPM transaction", appId: 15368, evidence: "rpm-workflow" },
    ]),
  };
  assert.throws(() => parseGitWorkerConfig(env), /Actions read/);
  assert.doesNotThrow(() =>
    parseGitWorkerConfig({ ...env, GITHUB_ACTIONS_READ: "true" }),
  );
});

test("production Git stays private and pins the main repository and checks", () => {
  const config = JSON.parse(
    readFileSync(import.meta.dirname + "/../git-production.jsonc", "utf8"),
  );
  assert.equal(config.workers_dev, false);
  assert.equal(config.preview_urls, false);
  assert.equal(config.routes, undefined);
  assert.equal(config.route, undefined);
  assert.deepEqual(config.secrets.required, [
    "GIT_SECRET",
    "GITHUB_APP_PRIVATE_KEY",
  ]);
  for (const name of config.secrets.required)
    assert.equal(config.vars[name], undefined);
  const env = parseGitWorkerConfig({
    ...config.vars,
    GIT_SECRET: secret,
    GITHUB_APP_PRIVATE_KEY: privateKey,
  });
  assert.equal(env.GITHUB_REPOSITORY, "rsturla/eternal-os");
  assert.equal(env.GITHUB_REPOSITORY_ID, 1449535699);
  assert.equal(env.GITHUB_REPOSITORY_NODE_ID, "R_kgDOVmYo0w");
  assert.equal(env.GITHUB_BRANCH, "main");
  assert.equal(env.REQUIRED_APPROVALS, "0");
  assert.ok(productionChecks(env.requiredChecks));
  assert.deepEqual(
    env.requiredChecks.filter((check) => check.evidence),
    [{ name: "RPM transaction", appId: 15368, evidence: "rpm-workflow" }],
  );
});
