import { test } from "node:test";
import assert from "node:assert/strict";
import {
  checkApprovals,
  type RepositoryConfig,
  type RequiredCheck,
} from "../src/approvals.ts";
import type { Candidate } from "../src/evidence.ts";

type Fetch = typeof fetch;

const HEAD = "1a2b3c4d5e6f7890a1b2c3d4e5f67890a1b2c3d4";
const OLD = "0123456789abcdef0123456789abcdef01234567";

// No required checks. Approval logic is tested in isolation with this.
function config(checks: readonly RequiredCheck[] = []): RepositoryConfig {
  return {
    repository: "owner/repo",
    branch: "main",
    token: "test-token",
    requiredChecks: checks,
  };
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

// Serve one PR node, optionally merged with overrides.
function serve(...over: Record<string, unknown>[]) {
  const request: Fetch = async () =>
    json({ data: { repository: { p0: prNode(...over) } } });
  return request;
}

function prNode(...over: Record<string, unknown>[]) {
  return Object.assign(
    {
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
    },
    ...over,
  );
}

// Check evidence for the frozen head commit.
function commitEvidence(
  contexts: unknown[],
  commitOver: Record<string, unknown> = {},
  pageOver: Record<string, unknown> = {},
) {
  return {
    commits: {
      nodes: [
        {
          commit: {
            oid: HEAD,
            statusCheckRollup: {
              contexts: {
                pageInfo: { hasNextPage: false },
                nodes: contexts,
                ...pageOver,
              },
            },
            ...commitOver,
          },
        },
      ],
    },
  };
}

function checkRun(
  name: string,
  appId: number,
  over: Record<string, unknown> = {},
) {
  return {
    __typename: "CheckRun",
    name,
    status: "COMPLETED",
    conclusion: "SUCCESS",
    checkSuite: { app: { databaseId: appId } },
    ...over,
  };
}

function statusContext(context: string, state = "SUCCESS") {
  return { __typename: "StatusContext", context, state };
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
  assert.match(body.query, /commits\(last: 1\)/);
  assert.match(body.query, /statusCheckRollup/);
  assert.match(body.query, /contexts\(first: 100\)/);
  assert.match(body.query, /on CheckRun \{ name status conclusion/);
  assert.match(body.query, /checkSuite \{ app \{ databaseId \} \}/);
  assert.match(body.query, /on StatusContext \{ context state \}/);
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

test("approves when every required check passes on the frozen head", async () => {
  const checks: readonly RequiredCheck[] = [
    { name: "build", appId: 12345 },
    { name: "external-status", appId: null },
  ];
  const request = serve(
    commitEvidence([
      checkRun("build", 12345),
      // Same name from another app must not matter, passing or failing.
      checkRun("build", 999),
      statusContext("external-status"),
    ]),
  );
  const result = await checkApprovals(
    config(checks),
    heads(),
    sendLater(),
    request,
  );
  assert.equal(result, "approved");
});

test("an empty required list means no checks are required", async () => {
  // No commits evidence in the response at all.
  const request = serve();
  const result = await checkApprovals(
    config([]),
    heads(),
    sendLater(),
    request,
  );
  assert.equal(result, "approved");
});

for (const [name, contexts, appId, expected] of [
  [
    "a same-name check run from another app",
    [checkRun("build", 999)],
    12345,
    "unavailable",
  ],
  [
    "a same-name check run without an app",
    [checkRun("build", 12345, { checkSuite: null })],
    12345,
    "unavailable",
  ],
  [
    "only a status context for an app-bound check",
    [statusContext("build")],
    12345,
    "unavailable",
  ],
  [
    "only a check run for a classic status check",
    [checkRun("build", 12345)],
    null,
    "unavailable",
  ],
  [
    "a pending check run",
    [checkRun("build", 12345, { status: "IN_PROGRESS" })],
    12345,
    "unavailable",
  ],
  [
    "a check run without a conclusion",
    [checkRun("build", 12345, { conclusion: null })],
    12345,
    "unavailable",
  ],
  [
    "a pending status context",
    [statusContext("build", "PENDING")],
    null,
    "unavailable",
  ],
  ["a truncated context page", [], 12345, "unavailable"],
  [
    "conflicting contexts for one required check",
    [
      checkRun("build", 12345),
      checkRun("build", 12345, { conclusion: "FAILURE" }),
    ],
    12345,
    "unavailable",
  ],
  [
    "a failed check run",
    [checkRun("build", 12345, { conclusion: "FAILURE" })],
    12345,
    "rejected",
  ],
  [
    "a cancelled check run",
    [checkRun("build", 12345, { conclusion: "CANCELLED" })],
    12345,
    "rejected",
  ],
  [
    "a failed status context",
    [statusContext("build", "FAILURE")],
    null,
    "rejected",
  ],
  [
    "an error status context",
    [statusContext("build", "ERROR")],
    null,
    "rejected",
  ],
  [
    "the owned failing check, not a passing same-name spoof",
    [
      checkRun("build", 12345, { conclusion: "FAILURE" }),
      checkRun("build", 999),
    ],
    12345,
    "rejected",
  ],
  [
    "agreeing duplicate successes for one required check",
    [checkRun("build", 12345), checkRun("build", 12345)],
    12345,
    "approved",
  ],
] as [string, unknown[], number | null, string][]) {
  test(`required check evidence: ${name}`, async () => {
    const evidence =
      name === "a truncated context page"
        ? commitEvidence(contexts, {}, { pageInfo: { hasNextPage: true } })
        : commitEvidence(contexts);
    const request = serve(evidence);
    const result = await checkApprovals(
      config([{ name: "build", appId }]),
      heads(),
      sendLater(),
      request,
    );
    assert.equal(result, expected);
  });
}

for (const [name, evidence] of [
  ["a missing commits field", {}],
  ["an empty commits page", { commits: { nodes: [] } }],
  [
    "a null status rollup",
    commitEvidence([checkRun("build", 12345)], { statusCheckRollup: null }),
  ],
  [
    "a missing context page info",
    commitEvidence([checkRun("build", 12345)], {}, { pageInfo: {} }),
  ],
  [
    "a rollup for another commit",
    commitEvidence([checkRun("build", 12345)], { oid: OLD }),
  ],
] as [string, Record<string, unknown>][]) {
  test(`unavailable with ${name}`, async () => {
    const request = serve(evidence);
    const result = await checkApprovals(
      config([{ name: "build", appId: 12345 }]),
      heads(),
      sendLater(),
      request,
    );
    assert.equal(result, "unavailable");
  });
}

// Missing check evidence cannot mask an approval withdrawal.
test("an unapproved PR with complete passing check evidence is rejected", async () => {
  const request = serve(
    { reviewDecision: "REVIEW_REQUIRED" },
    commitEvidence([checkRun("build", 12345)]),
  );
  const result = await checkApprovals(
    config([{ name: "build", appId: 12345 }]),
    heads(),
    sendLater(),
    request,
  );
  assert.equal(result, "rejected");
});

test("an unapproved PR with truncated check evidence is rejected", async () => {
  const request = serve(
    { reviewDecision: "REVIEW_REQUIRED" },
    commitEvidence([], {}, { pageInfo: { hasNextPage: true } }),
  );
  const result = await checkApprovals(
    config([{ name: "build", appId: 12345 }]),
    heads(),
    sendLater(),
    request,
  );
  assert.equal(result, "rejected");
});

test("an unapproved PR with a failed required check is rejected", async () => {
  const request = serve(
    { reviewDecision: "REVIEW_REQUIRED" },
    commitEvidence([checkRun("build", 12345, { conclusion: "FAILURE" })]),
  );
  const result = await checkApprovals(
    config([{ name: "build", appId: 12345 }]),
    heads(),
    sendLater(),
    request,
  );
  assert.equal(result, "rejected");
});

test("one PR with incomplete check evidence makes the batch unavailable", async () => {
  const request: Fetch = async () =>
    json({
      data: {
        repository: {
          p0: prNode(commitEvidence([checkRun("build", 12345)])),
          p1: prNode(
            commitEvidence([], {}, { pageInfo: { hasNextPage: true } }),
          ),
        },
      },
    });
  const two: Candidate["heads"] = [
    { pr: 101, head: HEAD },
    { pr: 202, head: HEAD },
  ];
  const result = await checkApprovals(
    config([{ name: "build", appId: 12345 }]),
    two,
    sendLater(),
    request,
  );
  assert.equal(result, "unavailable");
});

test("one PR with a failed required check rejects the batch", async () => {
  const request: Fetch = async () =>
    json({
      data: {
        repository: {
          p0: prNode(commitEvidence([checkRun("build", 12345)])),
          p1: prNode(
            commitEvidence([
              checkRun("build", 12345, { conclusion: "FAILURE" }),
            ]),
          ),
        },
      },
    });
  const two: Candidate["heads"] = [
    { pr: 101, head: HEAD },
    { pr: 202, head: HEAD },
  ];
  const result = await checkApprovals(
    config([{ name: "build", appId: 12345 }]),
    two,
    sendLater(),
    request,
  );
  assert.equal(result, "rejected");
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

test("invalid targets, batch sizes and check lists never reach GitHub", async () => {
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
  // No fallback for a missing, non-array or malformed required check list.
  await assert.rejects(
    checkApprovals(
      {
        repository: "owner/repo",
        branch: "main",
        token: "t",
      } as unknown as RepositoryConfig,
      heads(),
      sendLater(),
      request,
    ),
    /invalid requiredChecks/,
  );
  for (const requiredChecks of [
    "build",
    [{ name: "", appId: 12345 }],
    [{ name: "build", appId: "12345" }],
    [{ name: "build", appId: 1.5 }],
    [{ name: "build", appId: 0 }],
    [{ name: "build" }],
  ]) {
    await assert.rejects(
      checkApprovals(
        { ...config(), requiredChecks } as unknown as RepositoryConfig,
        heads(),
        sendLater(),
        request,
      ),
      /invalid requiredChecks/,
    );
  }
  assert.equal(calls.length, 0);
});

test("pending checks cannot hide a different PR's withdrawn approval", async () => {
  const pending = prNode();
  const withdrawn = prNode({ reviewDecision: "CHANGES_REQUESTED" });
  for (const [p0, p1] of [
    [pending, withdrawn],
    [withdrawn, pending],
  ]) {
    const { request } = capture({ data: { repository: { p0, p1 } } });
    assert.equal(
      await checkApprovals(
        config([{ name: "build", appId: 12345 }]),
        [...heads(), { pr: 202, head: HEAD }],
        sendLater(),
        request,
      ),
      "rejected",
    );
  }
});

test("only confirmation accepts an auto-merged PR with unchanged evidence", async () => {
  const policy = config([{ name: "build", appId: 12345 }]);
  const merged = {
    state: "MERGED",
    ...commitEvidence([checkRun("build", 12345)]),
  };
  assert.equal(
    await checkApprovals(policy, heads(), sendLater(), serve(merged)),
    "rejected",
  );
  const confirm = (override: Record<string, unknown>) =>
    checkApprovals(
      policy,
      heads(),
      sendLater(),
      serve(merged, override),
      "confirmation",
    );
  assert.equal(await confirm({}), "approved");
  assert.equal(await confirm({ state: "CLOSED" }), "rejected");
  assert.equal(await confirm({ headRefOid: OLD }), "rejected");
  assert.equal(
    await confirm({ reviewDecision: "CHANGES_REQUESTED" }),
    "rejected",
  );
  assert.equal(await confirm(commitEvidence([])), "unavailable");
});

test("zero approvals only applies to production with the full app-bound check set", async () => {
  const requiredChecks = [
    "Commits",
    "Lint / Lint",
    "RPM freshness",
    "RPM transaction",
  ].map((name) => ({ name, appId: 15368 }));
  const target: RepositoryConfig = {
    repository: "rsturla/eternal-os",
    repositoryId: "R_kgDOVmYo0w",
    branch: "main",
    token: "dummy",
    requiredChecks,
    requiredApprovals: 0,
  };
  const runs = requiredChecks.map((c) => checkRun(c.name, c.appId));
  const reviews = { pageInfo: { hasNextPage: false }, nodes: [] };
  const probe = (
    patch: Record<string, unknown> = {},
    cfg = target,
    phase: "admission" | "confirmation" = "admission",
  ) =>
    checkApprovals(
      cfg,
      heads(),
      Date.now() + 5000,
      async () =>
        json({
          data: {
            repository: {
              id: target.repositoryId,
              p0: prNode(
                { reviewDecision: null, latestOpinionatedReviews: reviews },
                commitEvidence(runs),
                patch,
              ),
            },
          },
        }),
      phase,
    );
  assert.equal(await probe(), "approved");
  assert.equal(
    await probe({ state: "MERGED" }, target, "confirmation"),
    "approved",
  );
  assert.equal(
    await probe({}, { ...target, requiredApprovals: 1 }),
    "rejected",
  );
  for (const patch of [
    { reviewDecision: "CHANGES_REQUESTED" },
    { reviewDecision: "REVIEW_REQUIRED" },
    { reviewDecision: undefined },
    {
      latestOpinionatedReviews: {
        ...reviews,
        nodes: [{ state: "CHANGES_REQUESTED" }],
      },
    },
    { isDraft: true },
    { headRefOid: OLD },
    { state: "MERGED" },
  ]) {
    assert.equal(await probe(patch), "rejected");
  }
  assert.equal(await probe(commitEvidence(runs.slice(1))), "unavailable");
  assert.equal(
    await probe(
      commitEvidence([
        ...runs.slice(1),
        checkRun("Commits", 15368, { conclusion: "FAILURE" }),
      ]),
    ),
    "rejected",
  );
  await assert.rejects(probe({}, { ...target, branch: "other" }), /target/);
  await assert.rejects(
    probe({}, { ...target, requiredChecks: requiredChecks.slice(1) }),
    /missing production checks/,
  );
  await assert.rejects(
    probe(
      {},
      {
        ...target,
        requiredChecks: requiredChecks.map((c) => ({ ...c, appId: null })),
      },
    ),
    /missing production checks/,
  );
});
