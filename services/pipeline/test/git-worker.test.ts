import assert from "node:assert/strict";
import { createVerify, generateKeyPairSync } from "node:crypto";
import { test } from "node:test";
import type { Intent, Result } from "../src/git-contract.ts";
import type { InstallationToken } from "../src/github-app.ts";
import {
  credentialStub,
  refreshCredential,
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

function credentialBinding(credential: InstallationToken | null = token()) {
  let name = "";
  const stub = {
    current: async () => credential,
    refresh: async () => undefined,
  };
  const namespace = {
    idFromName(id: string) {
      name = id;
      return id as unknown as DurableObjectId;
    },
    get() {
      return stub;
    },
  } as unknown as GitWorkerEnv["CREDENTIAL"];
  return { namespace, stub, name: () => name };
}

function environment(binding = credentialBinding()): GitWorkerEnv {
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
    CREDENTIAL: binding.namespace,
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
  let currentCalls = 0;
  const handle = gitWorker(
    environment(),
    async () => {
      throw new Error("unexpected GitHub request");
    },
    makeGit,
    async () => {
      currentCalls++;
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
  assert.equal(currentCalls, 0);
  assert.equal(await (await handle(request("/read"))).json(), tip);
  assert.equal(currentCalls, 1);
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

test("a missing credential is called once and returns the route-specific status", async () => {
  let currentCalls = 0;
  const handle = gitWorker(
    environment(),
    async () => {
      throw new Error("unexpected GitHub request");
    },
    makeGit,
    async () => {
      currentCalls++;
      return null;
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
  assert.equal(currentCalls, 3);
});

test("a credential error does not leak or dispatch a mutation", async () => {
  let currentCalls = 0;
  gitCalls.length = 0;
  const handle = gitWorker(
    environment(),
    async () => {
      throw new Error("unexpected GitHub request");
    },
    makeGit,
    async () => {
      currentCalls++;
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
  assert.equal(currentCalls, 2);
  assert.deepEqual(gitCalls, []);
});

test("invalid request policy blocks dispatch but leaves renewal independent", async () => {
  const binding = credentialBinding();
  const env = { ...environment(binding), REQUIRED_CHECKS: "{" };
  assert.throws(() => gitWorker(env));
  await refreshCredential(env);
  assert.equal(binding.name(), '["Iv1.testclient",42,907,"R_exact"]');
  await assert.rejects(async () =>
    refreshCredential({ ...env, GITHUB_INSTALLATION_ID: "0" }),
  );
});

test("the durable object is named by the exact credential identity tuple", async () => {
  const binding = credentialBinding();
  const stub = credentialStub(parseGitWorkerConfig(environment(binding)));
  assert.equal(binding.name(), '["Iv1.testclient",42,907,"R_exact"]');
  assert.deepEqual(await stub.current(), token());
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

test("workerd schedules renewal and serves every route with the current token", async (t) => {
  const { build } = await import("esbuild");
  const { Miniflare, convertV4MiniflareOptions } = await import("miniflare");
  const bundle = await build({
    entryPoints: ["src/git-entry.ts"],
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
          durableObjects: {
            CREDENTIAL: { className: "Credential", useSQLite: true },
          },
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
                  token: "ghs_scheduled_token",
                  expires_at: new Date(tokenExpiresAt).toISOString(),
                },
                201,
              );
            }
            assert.equal(request.url, "https://api.github.com/graphql");
            assert.equal(
              request.headers.get("Authorization"),
              "Bearer ghs_scheduled_token",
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

  const unavailable = await post("read", undefined);
  assert.equal(unavailable.status, 503);
  assert.equal(await unavailable.json(), "unavailable");
  assert.deepEqual(calls, []);

  const worker = await mf.getWorker("git");
  const scheduled = await worker.scheduled({
    scheduledTime: new Date(),
    cron: "* * * * *",
  });
  assert.equal(scheduled.outcome, "ok");

  const heads = [{ pr: 101, head }];
  const pushed = await post("push", {
    ...intent,
    sendBefore: Date.now() + 2000,
    heads,
  });
  assert.equal(await pushed.json(), "accepted");
  assert.equal(await (await post("read", undefined)).json(), tip);
  assert.equal(await (await post("verify", { heads })).json(), "approved");
  assert.deepEqual(calls, ["token", "approve", "push", "read", "approve"]);

  await worker.scheduled({ scheduledTime: new Date(), cron: "* * * * *" });
  assert.equal(calls.filter((call) => call === "token").length, 1);
});

test("the RPM workflow policy requires its own Actions read credential", () => {
  const binding = credentialBinding();
  const env = {
    ...environment(binding),
    REQUIRED_CHECKS: JSON.stringify([
      { name: "RPM transaction", appId: 15368, evidence: "rpm-workflow" },
    ]),
  };
  assert.throws(() => parseGitWorkerConfig(env), /Actions read/);
  credentialStub(parseGitWorkerConfig({ ...env, GITHUB_ACTIONS_READ: "true" }));
  assert.equal(
    binding.name(),
    '["Iv1.testclient",42,907,"R_exact","actions:read"]',
  );
});
