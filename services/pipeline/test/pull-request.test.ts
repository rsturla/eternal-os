import { test } from "node:test";
import assert from "node:assert/strict";
import { readChange, type PullRequestEnv } from "../src/pull-request.ts";

const base = "1111111111111111111111111111111111111111";
const head = "2222222222222222222222222222222222222222";
const zero = "0".repeat(40);
const policy = "a".repeat(64);

function env(overrides: Partial<PullRequestEnv> = {}): PullRequestEnv {
  return {
    GITHUB_REPOSITORY: "octocat/example",
    GITHUB_REPOSITORY_ID: "907",
    GITHUB_BRANCH: "main",
    GITHUB_READ_TOKEN: "ghs_read_token",
    POLICY: policy,
    ...overrides,
  };
}

function payload(overrides: Record<string, unknown> = {}) {
  return {
    number: 123,
    state: "open",
    draft: false,
    commits: 1,
    base: {
      ref: "main",
      sha: base,
      repo: { id: 907, full_name: "octocat/example" },
    },
    head: {
      sha: head,
      repo: { id: 907, full_name: "octocat/example" },
    },
    ...overrides,
  };
}

function respond(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

type Captured = {
  count: number;
  init?: RequestInit | undefined;
  url?: string | undefined;
};

function fetchReturning(body: unknown, calls?: Captured) {
  return (async (input: RequestInfo | URL, init?: RequestInit) => {
    if (calls) {
      calls.count++;
      calls.init = init;
      calls.url = String(input);
    }
    return respond(body);
  }) as unknown as typeof fetch;
}

test("returns an advisory one-commit change and makes a scoped read request", async () => {
  const calls: Captured = { count: 0 };
  const change = await readChange(env(), 123, fetchReturning(payload(), calls));

  assert.deepEqual(change, {
    pr: 123,
    head,
    parent: base,
    policy,
  });
  assert.equal(calls.count, 1);
  assert.equal(
    calls.url,
    "https://api.github.com/repos/octocat/example/pulls/123",
  );
  assert.equal(calls.init?.method, "GET");
  assert.equal(calls.init?.redirect, "manual");
  assert.ok(calls.init?.signal, "abort signal is missing");
  assert.equal(
    new Headers(calls.init?.headers).get("Authorization"),
    "Bearer ghs_read_token",
  );
});

test("returns null for closed, draft, retargeted, forked, and multi-commit PRs", async () => {
  const cases = [
    payload({ state: "closed" }),
    payload({ draft: true }),
    payload({ base: { ...payload().base, ref: "other" } }),
    payload({
      head: {
        ...payload().head,
        repo: { id: 908, full_name: "octocat/example" },
      },
    }),
    payload({ commits: 2 }),
    payload({ commits: 0 }),
    payload({ head: { ...payload().head, repo: null } }),
    payload({ head: { ...payload().head, sha: base } }),
  ];

  for (const body of cases) {
    assert.equal(await readChange(env(), 123, fetchReturning(body)), null);
  }
});

test("rejects invalid environment and PR IDs before any request", async () => {
  const cases: Array<[PullRequestEnv, number]> = [
    [env({ GITHUB_REPOSITORY: "octocat/example/extra" }), 123],
    [env({ GITHUB_REPOSITORY: "../example" }), 123],
    [env({ GITHUB_REPOSITORY_ID: "0" }), 123],
    [env({ GITHUB_REPOSITORY_ID: "907.0" }), 123],
    [env({ GITHUB_BRANCH: "bad..branch" }), 123],
    [env({ GITHUB_READ_TOKEN: "" }), 123],
    [env({ GITHUB_READ_TOKEN: "bad token" }), 123],
    [env({ POLICY: "invalid" }), 123],
    [env(), 0],
    [env(), 1.5],
  ];

  for (const [configuration, pr] of cases) {
    const calls = { count: 0 };
    await assert.rejects(
      readChange(configuration, pr, fetchReturning(payload(), calls)),
      /invalid|unsafe/,
    );
    assert.equal(calls.count, 0);
  }
});

test("rejects malformed responses and invalid commit identities", async () => {
  const cases = [
    payload({ draft: undefined }),
    payload({ commits: -1 }),
    payload({ number: 124 }),
    payload({ base: { ...payload().base, sha: zero } }),
    payload({ head: { ...payload().head, sha: zero } }),
  ];

  for (const body of cases) {
    await assert.rejects(
      readChange(env(), 123, fetchReturning(body)),
      /malformed pull request response|response number mismatch|invalid commit range/,
    );
  }
});

test("rejects responses for another repository without treating them as ineligible", async () => {
  await assert.rejects(
    readChange(
      env(),
      123,
      fetchReturning(
        payload({
          base: {
            ...payload().base,
            repo: { id: 907, full_name: "octocat/other" },
          },
        }),
      ),
    ),
    /pull request target mismatch/,
  );
  await assert.rejects(
    readChange(
      env(),
      123,
      fetchReturning(
        payload({
          base: {
            ...payload().base,
            repo: { id: 908, full_name: "octocat/example" },
          },
        }),
      ),
    ),
    /pull request target mismatch/,
  );
});

test("an unavailable response never leaks the bearer token or retries redirects", async () => {
  let calls = 0;
  const request: typeof fetch = async (_input, init) => {
    calls++;
    assert.equal(init?.redirect, "manual");
    return Response.redirect("https://example.invalid/", 307);
  };

  await assert.rejects(readChange(env(), 123, request), (error) => {
    assert.ok(error instanceof Error);
    assert.match(error.message, /pull request unavailable with status 307/);
    assert.equal(error.message.includes("ghs_read_token"), false);
    return true;
  });
  assert.equal(calls, 1);
});
