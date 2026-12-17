import assert from "node:assert/strict";
import { test } from "node:test";
import type { Intent } from "../src/git-contract.ts";
import { GraphqlGit } from "../src/graphql-git.ts";

const endpoint = "https://api.github.com/graphql";
const token = "ghs_test_token";
const parent = "1".repeat(40);
const tip = "2".repeat(40);

type Config = {
  repositoryId: string;
  branch: string;
  token: string;
  expiresAt: number;
};

function config(overrides: Partial<Config> = {}): Config {
  return {
    repositoryId: "R_opaque_repository_node_id",
    branch: "release/1.2",
    token,
    expiresAt: Date.now() + 60_000,
    ...overrides,
  };
}

function intent(overrides: Partial<Intent> = {}): Intent {
  return {
    attempt: 7,
    parent,
    tip,
    sendBefore: Date.now() + 60_000,
    ...overrides,
  } as Intent;
}

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function graphqlData(data: unknown, status = 200) {
  return jsonResponse({ data }, status);
}

type Recorded = {
  input: RequestInfo | URL;
  init: RequestInit;
  body: Record<string, unknown>;
};

function transport(result: Response | Error) {
  const calls: Recorded[] = [];
  const request = (async (input: RequestInfo | URL, init?: RequestInit) => {
    assert.ok(init, "request init is missing");
    const body = JSON.parse(String(init.body)) as Record<string, unknown>;
    calls.push({ input, init, body });
    if (result instanceof Error) throw result;
    return result;
  }) as typeof fetch;

  return { calls, request };
}

function git(
  overrides: Partial<Config> = {},
  result: Response | Error = new Response(null),
) {
  const transport_ = transport(result);
  return {
    ...transport_,
    git: new GraphqlGit(config(overrides), transport_.request),
  };
}

function assertDispatch(
  call: Recorded,
  expectedVariables: Record<string, unknown>,
) {
  assert.equal(String(call.input), endpoint);
  assert.equal(call.init.method, "POST");
  assert.equal(call.init.redirect, "manual");
  assert.equal(
    new Headers(call.init.headers).get("authorization"),
    `Bearer ${token}`,
  );
  assert.equal(
    new Headers(call.init.headers).get("content-type"),
    "application/json",
  );
  assert.deepEqual(Object.keys(call.body).sort(), ["query", "variables"]);
  assert.deepEqual(call.body.variables, expectedVariables);
  assert.ok(!JSON.stringify(call.body).includes(token));
}

test("read dispatches one exact GraphQL query", async () => {
  const expected = "3".repeat(40);
  const fixture = git(
    {},
    graphqlData({
      node: {
        ref: {
          prefix: "refs/heads/",
          name: "release/1.2",
          target: { oid: expected },
        },
      },
    }),
  );

  assert.equal(await fixture.git.read(), expected);
  assert.equal(fixture.calls.length, 1);
  assertDispatch(fixture.calls[0]!, {
    id: config().repositoryId,
    ref: "refs/heads/release/1.2",
  });

  const query = String(fixture.calls[0]!.body.query);
  assert.match(query, /node\(id:\s*\$id\)/);
  assert.match(query, /\.\.\.\s*on\s*Repository/);
  assert.match(query, /ref\(qualifiedName:\s*\$ref\)/);
  assert.match(query, /prefix/);
  assert.match(query, /name/);
  assert.match(query, /target\s*\{\s*oid\s*\}/);
});

test("push dispatches one exact conditional GraphQL mutation", async () => {
  const fixture = git(
    {},
    graphqlData({ updateRefs: { clientMutationId: "7" } }),
  );

  assert.equal(await fixture.git.push(intent()), "accepted");
  assert.equal(fixture.calls.length, 1);
  assertDispatch(fixture.calls[0]!, {
    input: {
      repositoryId: config().repositoryId,
      clientMutationId: "7",
      refUpdates: [
        {
          name: "refs/heads/release/1.2",
          beforeOid: parent,
          afterOid: tip,
          force: false,
        },
      ],
    },
  });

  const mutation = String(fixture.calls[0]!.body.query);
  assert.match(mutation, /updateRefs\(input:\s*\$input\)/);
  assert.match(mutation, /clientMutationId/);
});

test("read rejects malformed refs and object IDs without leaking errors", async () => {
  const malformed = [
    null,
    { node: null },
    { node: { ref: null } },
    {
      node: {
        ref: { prefix: "refs/heads/", name: "other", target: { oid: parent } },
      },
    },
    {
      node: {
        ref: { prefix: "refs/heads/", name: "release/1.2", target: null },
      },
    },
    {
      node: {
        ref: {
          prefix: "refs/heads/",
          name: "release/1.2",
          target: { oid: "not-an-oid" },
        },
      },
    },
    {
      node: {
        ref: {
          prefix: "refs/heads/",
          name: "release/1.2",
          target: { oid: "0".repeat(40) },
        },
      },
    },
  ];

  for (const data of malformed) {
    const fixture = git({}, graphqlData(data));
    await assert.rejects(fixture.git.read(), (error: unknown) => {
      assert.ok(error instanceof Error);
      assert.doesNotMatch(error.message, new RegExp(token));
      return true;
    });
  }
});

test("push rejects zero object IDs before dispatch", async () => {
  const zero = "0".repeat(40);
  for (const [before, after] of [
    [parent, parent],
    [zero, tip],
    [parent, zero],
  ] as const) {
    const fixture = git();
    assert.equal(
      await fixture.git.push(intent({ parent: before, tip: after })),
      "rejected",
    );
    assert.deepEqual(fixture.calls, []);
  }
});

test("expired credentials and intents are never dispatched", async () => {
  const expired = git({ expiresAt: Date.now() - 1 });
  await assert.rejects(expired.git.read(), /token/);
  assert.deepEqual(expired.calls, []);
  assert.equal(await expired.git.push(intent()), "unavailable");
  assert.deepEqual(expired.calls, []);

  const fixture = git();
  assert.equal(
    await fixture.git.push(intent({ sendBefore: Date.now() - 1 })),
    "expired",
  );
  assert.equal(
    await fixture.git.push(intent({ sendBefore: Date.now() })),
    "expired",
  );
  assert.deepEqual(fixture.calls, []);
});

test("an ambiguous mutation response is unknown without a replay", async () => {
  const responses = [
    new Response("{", { status: 200 }),
    jsonResponse({}),
    jsonResponse({ data: null }),
    graphqlData({ updateRefs: null }),
    graphqlData({ updateRefs: { clientMutationId: "wrong" } }),
    jsonResponse({
      data: { updateRefs: null },
      errors: [
        { type: "UNPROCESSABLE", message: "rejecting non-fast forward update" },
      ],
    }),
    jsonResponse({
      data: null,
      errors: [{ message: "Something went wrong while executing your query" }],
    }),
    new Response(null, { status: 500 }),
  ];

  for (const response of responses) {
    const fixture = git({}, response);
    assert.equal(await fixture.git.push(intent()), "unknown");
    assert.equal(fixture.calls.length, 1);
    assert.ok(!JSON.stringify(fixture.calls[0]!.body).includes(token));
  }
});

test("an interrupted mutation is unknown and does not replay or leak", async () => {
  const fixture = git({}, Error("connection interrupted"));

  assert.equal(await fixture.git.push(intent()), "unknown");
  assert.equal(fixture.calls.length, 1);
  assert.ok(!JSON.stringify(fixture.calls[0]!.body).includes(token));
});
