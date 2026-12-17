import { test } from "node:test";
import assert from "node:assert/strict";
import { checkApprovals, type RepositoryConfig } from "../src/approvals.ts";
import type { Candidate } from "../src/evidence.ts";

type Fetch = typeof fetch;

const HEAD = "1a2b3c4d5e6f7890a1b2c3d4e5f67890a1b2c3d4";
const OLD = "0123456789abcdef0123456789abcdef01234567";

function config(): RepositoryConfig {
  return { repository: "owner/repo", branch: "main", token: "test-token" };
}

function heads(): Candidate["heads"] {
  return [{ pr: 101, head: HEAD }];
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

interface Call {
  url: string;
  init?: RequestInit | undefined;
}

function capture(over: Record<string, unknown> = {}) {
  const calls: Call[] = [];
  const request: Fetch = async (input, init) => {
    calls.push({ url: String(input), init });
    const data = { repository: { p0: prNode() } };
    return json({ data, ...over });
  };
  return { calls, request };
}

function prNode(over: Record<string, unknown> = {}) {
  return {
    state: "OPEN",
    isDraft: false,
    baseRefName: "main",
    headRefOid: HEAD,
    reviewDecision: "APPROVED",
    author: { login: "author" },
    latestOpinionatedReviews: {
      pageInfo: { hasNextPage: false },
      nodes: [
        {
          state: "APPROVED",
          commit: { oid: HEAD },
          author: { __typename: "User", login: "reviewer" },
        },
      ],
    },
    ...over,
  };
}

test("approves and sends one bounded read-only request", async () => {
  const { calls, request } = capture();
  const result = await checkApprovals(config(), heads(), sendLater(), request);
  assert.equal(result, "approved");
  assert.equal(calls.length, 1);
  const call = calls[0]!;
  assert.equal(call.url, "https://api.github.com/graphql");
  assert.equal(call.init?.method, "POST");
  assert.equal(
    new Headers(call.init?.headers).get("Authorization"),
    "Bearer test-token",
  );
  const body = JSON.parse(String(call.init?.body)) as {
    query: string;
    variables: Record<string, unknown>;
  };
  assert.deepEqual(body.variables, { owner: "owner", name: "repo", p0: 101 });
  assert.match(body.query, /\$p0: Int!/);
  assert.match(body.query, /p0: pullRequest\(number: \$p0\)/);
  assert.match(body.query, /latestOpinionatedReviews/);
  assert.ok(!/mutation/i.test(body.query));
});

test("queries each frozen PR with its own alias", async () => {
  const calls: Call[] = [];
  const request: Fetch = async (input, init) => {
    calls.push({ url: String(input), init });
    return json({
      data: {
        repository: {
          p0: prNode(),
          p1: prNode({
            headRefOid: OLD,
            latestOpinionatedReviews: {
              pageInfo: { hasNextPage: false },
              nodes: [
                {
                  state: "APPROVED",
                  commit: { oid: OLD },
                  author: { __typename: "User", login: "reviewer" },
                },
              ],
            },
          }),
        },
      },
    });
  };
  const two: Candidate["heads"] = [
    { pr: 101, head: HEAD },
    { pr: 202, head: OLD },
  ];
  const result = await checkApprovals(config(), two, sendLater(), request);
  assert.equal(result, "approved");
  const body = JSON.parse(String(calls[0]?.init?.body)) as {
    query: string;
    variables: Record<string, unknown>;
  };
  assert.match(body.query, /\$p1: Int!/);
  assert.match(body.query, /p1: pullRequest\(number: \$p1\)/);
  assert.deepEqual(body.variables.p1, 202);
});

for (const [name, over] of [
  [
    "truncated reviews",
    {
      latestOpinionatedReviews: {
        ...prNode().latestOpinionatedReviews,
        pageInfo: { hasNextPage: true },
      },
    },
  ],
  ["closed", { state: "CLOSED" }],
  ["draft", { isDraft: true }],
  ["wrong base", { baseRefName: "other" }],
  ["wrong head", { headRefOid: OLD }],
  ["review required", { reviewDecision: "REVIEW_REQUIRED" }],
  ["changes requested", { reviewDecision: "CHANGES_REQUESTED" }],
  [
    "changes requested in latest reviews",
    {
      latestOpinionatedReviews: {
        pageInfo: { hasNextPage: false },
        nodes: [
          {
            state: "CHANGES_REQUESTED",
            commit: { oid: HEAD },
            author: { __typename: "User", login: "reviewer" },
          },
        ],
      },
    },
  ],
  [
    "bot reviewer only",
    {
      latestOpinionatedReviews: {
        pageInfo: { hasNextPage: false },
        nodes: [
          {
            state: "APPROVED",
            commit: { oid: HEAD },
            author: { __typename: "Bot", login: "bot" },
          },
        ],
      },
    },
  ],
  [
    "author self-approval only",
    {
      latestOpinionatedReviews: {
        pageInfo: { hasNextPage: false },
        nodes: [
          {
            state: "APPROVED",
            commit: { oid: HEAD },
            author: { __typename: "User", login: "AUTHOR" },
          },
        ],
      },
    },
  ],
  [
    "approval on older commit",
    {
      latestOpinionatedReviews: {
        pageInfo: { hasNextPage: false },
        nodes: [
          {
            state: "APPROVED",
            commit: { oid: OLD },
            author: { __typename: "User", login: "reviewer" },
          },
        ],
      },
    },
  ],
  [
    "no human approval",
    {
      latestOpinionatedReviews: { pageInfo: { hasNextPage: false }, nodes: [] },
    },
  ],
] as [string, Record<string, unknown>][]) {
  test(`rejects when ${name}`, async () => {
    const request: Fetch = async () =>
      json({ data: { repository: { p0: prNode(over) } } });
    const result = await checkApprovals(
      config(),
      heads(),
      sendLater(),
      request,
    );
    assert.equal(result, "rejected");
  });
}

for (const [name, respond] of [
  [
    "fetch throws",
    (() => {
      const failure: Fetch = async () => {
        throw new Error("network down");
      };
      return failure;
    })(),
  ],
  ["rate limited", (async () => json({}, 429)) as Fetch],
  ["forbidden", (async () => json({}, 403)) as Fetch],
  ["server error", (async () => json({}, 500)) as Fetch],
  [
    "graphql errors",
    (async () =>
      json({ data: null, errors: [{ message: "bad token" }] })) as Fetch,
  ],
  [
    "missing repository",
    (async () => json({ data: { repository: null } })) as Fetch,
  ],
  [
    "missing pr node",
    (async () => json({ data: { repository: { p0: null } } })) as Fetch,
  ],
  [
    "malformed json",
    (async () => new Response("not json", { status: 200 })) as Fetch,
  ],
] as [string, Fetch][]) {
  test(`returns unavailable when ${name}`, async () => {
    const result = await checkApprovals(
      config(),
      heads(),
      sendLater(),
      respond,
    );
    assert.equal(result, "unavailable");
  });
}

test("expired when the deadline already passed, without a request", async () => {
  const { calls, request } = capture();
  const result = await checkApprovals(
    config(),
    heads(),
    Date.now() - 1,
    request,
  );
  assert.equal(result, "expired");
  assert.equal(calls.length, 0);
});

test("expired when the request outlives the deadline", async () => {
  const request: Fetch = () => new Promise<Response>(() => {});
  const result = await checkApprovals(
    config(),
    heads(),
    Date.now() + 20,
    request,
  );
  assert.equal(result, "expired");
});

function sendLater() {
  return Date.now() + 60000;
}

test("one unapproved PR blocks the entire batch", async () => {
  const { request } = capture({
    data: {
      repository: {
        p0: prNode(),
        p1: prNode({ reviewDecision: "REVIEW_REQUIRED" }),
      },
    },
  });
  assert.equal(
    await checkApprovals(
      config(),
      [...heads(), { pr: 202, head: HEAD }],
      sendLater(),
      request,
    ),
    "rejected",
  );
});

test("invalid targets and batch sizes never reach GitHub", async () => {
  const { calls, request } = capture();
  await assert.rejects(
    checkApprovals(
      { ...config(), repository: "owner/repo/extra" },
      heads(),
      sendLater(),
      request,
    ),
  );
  for (const batch of [[], Array(65).fill(heads()[0])]) {
    await assert.rejects(checkApprovals(config(), batch, sendLater(), request));
  }
  assert.equal(calls.length, 0);
});
