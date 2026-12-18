import { test } from "node:test";
import assert from "node:assert/strict";
import {
  currentPreparation,
  preparedRelease,
  statement,
} from "../src/prepared-release.ts";
import { linearCommits, verifyRelease } from "../src/release-evidence.ts";

const base = "a".repeat(40),
  head = "b".repeat(40),
  source = "c".repeat(40),
  tree = "d".repeat(40),
  generation = "e".repeat(64);
const ref = `ci/rebuild/1/${base}/${source}/${head}`;
const input = {
  parent: base,
  heads: [{ pr: 1, head, rpmRun: 5 }],
  commits: [head],
  policy: "1".repeat(64),
  attempt: 1,
};
const candidate = {
  run: 7,
  inputs: 6,
  id: 8,
  source,
  digest: "sha256:" + "f".repeat(64),
  pool: "sha256:" + "2".repeat(64),
  state: "3".repeat(64),
};
const ready = { base, head, tree, parent: generation, lint: 6, candidate };
const attempt = {
  base,
  head,
  tree,
  source,
  accepted: true,
  generation,
  ref,
  run: 6,
};
const state = {
  commit: base,
  generation,
  unpublished: [],
  ready: { 1: ready },
  attempts: { 1: attempt },
};
const prepared = preparedRelease(input, { state });

test("admission is derived from the confirmed base and exact sealed snapshot", async () => {
  const loaded = await currentPreparation(input, async (url, init) => {
    assert.equal(url, "https://preparations.internal/integration");
    assert.equal(init?.method, "GET");
    assert.equal(init?.redirect, "manual");
    return Response.json({ state });
  });
  const result = await statement(loaded);
  assert.equal(result.snapshot, "f".repeat(64));
  const empty = await statement(
    preparedRelease(input, {
      state: { ...state, ready: { 1: { ...ready, candidate: null } } },
    }),
  );
  assert.notEqual(result.root, empty.root);
  assert.notEqual(result.snapshot, empty.snapshot);
  assert.notEqual(
    (
      await statement({
        ...loaded,
        ready: { ...ready, candidate: { ...candidate, inputs: 10 } },
      })
    ).root,
    result.root,
  );
});
test("reject stale attempts, unrelated heads, unconfirmed releases and caller digests", () => {
  for (const edit of [
    { accepted: false },
    { tree: source },
    { head: tree },
    { base: source },
    { source: tree },
    { generation: "other" },
    { ref: "main" },
    { run: 100 },
  ]) {
    assert.throws(() =>
      preparedRelease(input, {
        state: { ...state, attempts: { 1: { ...attempt, ...edit } } },
      }),
    );
  }
  for (const edit of [
    { commit: source },
    { generation: "old" },
    { ready: {} },
    { unpublished: [{}] },
  ])
    assert.throws(() =>
      preparedRelease(input, { state: { ...state, ...edit } }),
    );
  for (const edit of [
    { snapshot: generation },
    { commits: [source] },
    { heads: [{ pr: 1, head }] },
    { heads: [...input.heads, ...input.heads] },
  ])
    assert.throws(() => preparedRelease({ ...input, ...edit }, { state }));
});
function github(
  change: (data: Record<string, unknown>) => void = () => {},
  chain = [head],
): typeof fetch {
  return async (url, init) => {
    assert.equal(init?.redirect, "manual");
    assert.equal(
      new Headers(init?.headers).get("Authorization"),
      "Bearer test",
    );
    const path = String(url).split("eternal-os/")[1]!;
    const id = Number(path.split("/")[2]);
    let data: Record<string, unknown>;
    if (path.startsWith("compare/")) {
      assert.equal(path, "compare/" + base + "..." + head);
      data = {
        status: "ahead",
        behind_by: 0,
        ahead_by: chain.length,
        total_commits: chain.length,
        merge_base_commit: { sha: base },
        commits: chain.map((sha, i) => ({
          sha,
          parents: [{ sha: chain[i - 1] ?? base }],
        })),
      };
    } else if (path.startsWith("git/commits/")) {
      const sha = path.split("/")[2];
      data = {
        sha,
        tree: { sha: tree },
        parents: (sha === source ? [base, head] : [chain.at(-2) ?? base]).map(
          (sha) => ({
            sha,
          }),
        ),
      };
    } else if (path.includes("/artifacts?")) {
      const release = id === 7;
      data = {
        total_count: 1,
        artifacts: [
          {
            id: release ? 8 : 9,
            expired: false,
            name: release ? "release-candidate" : "acceptance-inputs",
            digest: release ? candidate.digest : candidate.pool,
            workflow_run: { id, head_sha: source },
          },
        ],
      };
    } else
      data = {
        id,
        repository: { id: 1449535699 },
        workflow_id: 410486119,
        path: ".github/workflows/ci.yml",
        event: "workflow_dispatch",
        run_attempt: 1,
        head_sha: source,
        head_branch: ref,
        status: "completed",
        conclusion: "success",
      };
    change(data);
    return Response.json(data);
  };
}
test("verification rechecks trees, parents, workflow identities and both archived digests", async () => {
  await verifyRelease(prepared, "test", github());
  for (const edit of [
    { parents: [] },
    { tree: { sha: head } },
    { head_sha: head },
    { conclusion: "failure" },
    { workflow_id: 1 },
    { run_attempt: 2 },
    { total_count: 2 },
  ]) {
    await assert.rejects(
      verifyRelease(
        prepared,
        "test",
        github((data) => Object.assign(data, edit)),
      ),
    );
  }
  for (const name of ["acceptance-inputs", "release-candidate"]) {
    await assert.rejects(
      verifyRelease(
        prepared,
        "test",
        github((data) => {
          const a = (
            data.artifacts as { name: string; digest: string }[] | undefined
          )?.[0];
          if (a?.name === name) a.digest = "sha256:" + generation;
        }),
      ),
    );
  }
});

test("the release receipt requires a current verified admission and unchanged preparation", async () => {
  const { confirmed, default: worker } = await import("../src/confirmed.ts");
  const data = await statement(prepared);
  const gate = {
    releaseState: async () => ({ firstOpen: 2, confirmed: 1, blocked: false }),
    eligible: async () => data,
  };
  const req = { pr: 1, commit: head };
  const current = async () => Response.json({ state });
  assert.deepEqual(await confirmed(req, gate, current), { ...req, ready });
  await assert.rejects(
    confirmed({ ...req, pr: 2 }, gate, current),
    /wrong landing/,
  );
  await assert.rejects(
    confirmed(
      req,
      {
        ...gate,
        releaseState: async () => ({
          firstOpen: 2,
          confirmed: 1,
          blocked: true,
        }),
      },
      current,
    ),
    /no confirmed/,
  );
  await assert.rejects(
    confirmed(
      req,
      { ...gate, eligible: async () => ({ ...data, snapshot: generation }) },
      current,
    ),
    /changed/,
  );
  await assert.rejects(
    confirmed(req, gate, async () =>
      Response.json({
        state: { ...state, ready: { 1: { ...ready, candidate: null } } },
      }),
    ),
    /changed/,
  );
  const denied = await worker.fetch(
    new Request("https://test/confirmed", {
      method: "POST",
      body: JSON.stringify(req),
    }),
    {} as never,
  );
  assert.equal(denied.status, 403);
});

test("only the tip of the verified linear series can receive a release receipt", async () => {
  const { confirmed } = await import("../src/confirmed.ts");
  const first = "f".repeat(40);
  const commits = [first, head];
  const change = preparedRelease({ ...input, commits }, { state });
  await verifyRelease(change, "test", github(undefined, commits));
  await assert.rejects(
    verifyRelease(change, "test", github(undefined, [tree, head])),
    /wrong signed history/,
  );
  await assert.rejects(
    verifyRelease(prepared, "test", github(undefined, commits)),
    /parents/,
  );
  const gate = {
    releaseState: async () => ({ firstOpen: 2, confirmed: 1, blocked: false }),
    eligible: () => statement(change),
  };
  const current = async () => Response.json({ state });
  assert.deepEqual(await confirmed({ pr: 1, commit: head }, gate, current), {
    pr: 1,
    commit: head,
    ready,
  });
  await assert.rejects(
    confirmed({ pr: 1, commit: first }, gate, current),
    /wrong landing/,
  );
});
test("reject incomplete comparisons, divergent histories, merges and repeated commits", async () => {
  const first = "f".repeat(40);
  const link = { sha: first, parents: [{ sha: base }] };
  for (const edit of [
    { status: "diverged" },
    { behind_by: 1 },
    { merge_base_commit: { sha: tree } },
    { total_commits: 3 },
    { ahead_by: 1 },
    { commits: [link, { sha: head, parents: [{ sha: base }] }] },
    {
      commits: [link, { sha: head, parents: [{ sha: first }, { sha: base }] }],
    },
  ]) {
    await assert.rejects(
      linearCommits(
        base,
        head,
        "test",
        github((data) => Object.assign(data, edit), [first, head]),
      ),
    );
  }
  for (const chain of [
    [first],
    [base, head],
    [first, first, head],
    [
      ...Array.from({ length: 128 }, (_, i) =>
        i.toString(16).padStart(40, "0"),
      ),
      head,
    ],
  ]) {
    await assert.rejects(
      linearCommits(base, head, "test", github(undefined, chain)),
    );
    assert.throws(() =>
      preparedRelease({ ...input, commits: chain }, { state }),
    );
  }
});

test("direct infrastructure requires the head's own empty PR transaction", async () => {
  const direct = (edit = {}, result = {}) =>
    preparedRelease(input, {
      state: {
        ...state,
        ready: { 1: { ...ready, candidate: null, lint: 5, ...result } },
        attempts: { 1: { ...attempt, ref: "", source: head, run: 5, ...edit } },
      },
    });
  const pr = direct();
  assert.throws(() => direct({ source }));
  assert.throws(() => direct({ run: 6 }, { lint: 6 }));
  assert.throws(() =>
    direct({}, { candidate: { ...candidate, source: head } }),
  );
  const workflow = (event: string) =>
    github((data) => {
      if (data.workflow_id)
        Object.assign(data, { event, head_sha: head, head_branch: "feature" });
    });
  await verifyRelease(pr, "test", workflow("pull_request"));
  await assert.rejects(
    verifyRelease(pr, "test", workflow("workflow_dispatch")),
  );
});

test("a behind PR binds the original head and the exact linear CI tip to the receipt", async () => {
  const reviewed = "1".repeat(40);
  const linear = { ...ready, landing: [source] };
  const change = { ...input, commits: [source] };
  const record = { state: { ...state, ready: { 1: linear } } };
  const value = preparedRelease(change, record);
  assert.throws(() => preparedRelease(input, record));
  assert.throws(() => preparedRelease(change, { state }));
  assert.throws(() =>
    preparedRelease(change, {
      state: { ...record.state, attempts: { 1: { ...attempt, ref: "" } } },
    }),
  );
  const api = github((data) => {
    if (data.status === "ahead") {
      data.status = "diverged";
      data.behind_by = 1;
      data.merge_base_commit = { sha: reviewed };
      data.commits = [{ sha: head, parents: [{ sha: reviewed }] }];
    } else if (data.sha === source) data.parents = [{ sha: base }];
  });
  await verifyRelease(value, "test", api);
  await assert.rejects(
    verifyRelease(value, "test", github()),
    /wrong reviewed/,
  );
  await assert.rejects(
    verifyRelease(value, "test", async (url, init) => {
      if (String(url).endsWith("commits/" + source)) return github()(url, init);
      return api(url, init);
    }),
    /wrong prepared/,
  );
  const data = await statement(value);
  const gate = {
    releaseState: async () => ({ firstOpen: 2, confirmed: 1, blocked: false }),
    eligible: async () => data,
  };
  const { confirmed } = await import("../src/confirmed.ts");
  const request = async () => Response.json(record);
  assert.deepEqual(await confirmed({ pr: 1, commit: source }, gate, request), {
    pr: 1,
    commit: source,
    ready: linear,
  });
  await assert.rejects(
    confirmed({ pr: 1, commit: head }, gate, request),
    /wrong landing/,
  );
});
