import { githubPreparer } from "../src/github-candidate.ts";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import {
  symlinkSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import { gitEnv } from "../src/git.ts";
import {
  prepareCandidate,
  prepareCandidateTree,
} from "../src/prepare-candidate.ts";
import { trialCandidate } from "./shadow-selection.ts";

function fixture(t: TestContext) {
  const repo = mkdtempSync(join(tmpdir(), "candidate-test-"));
  t.after(() => rmSync(repo, { recursive: true, force: true }));
  const git = (...args: string[]) =>
    execFileSync("git", args, {
      cwd: repo,
      env: gitEnv(),
      stdio: "pipe",
      encoding: "utf8",
    }).trim();
  git("init", "--template=", "-b", "main");
  git("config", "user.name", "Reviewer Test");
  git("config", "user.email", "test@example.invalid");
  mkdirSync(join(repo, "packages/demo"), { recursive: true });
  function commit(path: string, body: string) {
    writeFileSync(join(repo, path), body);
    git("add", path);
    git("commit", "-qm", body);
    return git("rev-parse", "HEAD");
  }
  const parent = commit("packages/demo/package.yaml", "original");
  git("switch", "-c", "pr");
  const head = commit("packages/demo/package.yaml", "reviewed");
  git("switch", "main");
  return { repo, git, commit, parent, head };
}
test("preparation preserves refs and author, and recomputes against each new base", (t) => {
  const { repo, git, commit, parent, head } = fixture(t);
  assert.equal(prepareCandidate(repo, parent, head), head);
  const base = commit("README.md", "advance");
  const trial = trialCandidate(base, head, repo);
  assert.equal(trial.state, "prepared");
  assert.deepEqual(trial.packages, ["demo"]);
  assert.throws(() => git("cat-file", "-e", trial.tip!));
  const first = prepareCandidate(repo, base, head);
  assert.equal(first, trial.tip);
  assert.equal(git("rev-parse", first + "^"), base);
  assert.equal(git("show", first + ":README.md"), "advance");
  assert.equal(git("show", first + ":packages/demo/package.yaml"), "reviewed");
  assert.equal(
    git("show", "-s", "--format=%an %ae %s", first),
    git("show", "-s", "--format=%an %ae %s", head),
  );
  assert.equal(git("rev-parse", "pr"), head);
  assert.equal(git("rev-parse", "main"), base);
  const next = commit("README.md", "later");
  const second = prepareCandidate(repo, next, head);
  assert.notEqual(second, first);
  assert.equal(git("rev-parse", second + "^"), next);
});
test("even clean merges must not combine changes to the same recipe", (t) => {
  const { repo, commit, head } = fixture(t);
  const base = commit("packages/demo/other", "concurrent");
  assert.throws(() => prepareCandidate(repo, base, head), /overlapping recipe/);
  assert.equal(trialCandidate(base, head, repo).state, "recipe-overlap");
});
test("conflicts, extra commits, merge heads and already integrated changes stop preparation", (t) => {
  const { repo, git, commit, parent, head } = fixture(t);
  const base = commit("README.md", "one");
  git("switch", "pr");
  const extra = commit("README.md", "two");
  assert.throws(() => prepareCandidate(repo, base, extra), /single change/);
  assert.throws(() => prepareCandidate(repo, base, head.slice(1)));
  assert.throws(() => prepareCandidate(repo, head, head));
  const merge = git(
    "commit-tree",
    base + "^{tree}",
    "-p",
    base,
    "-p",
    head,
    "-m",
    "merge",
  );
  assert.throws(() => prepareCandidate(repo, base, merge), /single-parent/);
  git("switch", "-c", "conflict", parent);
  const conflict = commit("README.md", "conflicting");
  assert.throws(() => prepareCandidate(repo, base, conflict));
  assert.equal(git("rev-parse", "main"), base);
});

test("GitHub handoff verifies the reviewed object before creating only the exact tree and commit", async (t) => {
  const { repo, git, commit, parent, head } = fixture(t);
  const base = commit("README.md", "advance");
  const tip = prepareCandidate(repo, base, head);
  const tree = (oid: string) => git("rev-parse", oid + "^{tree}");
  const target = {
    repositoryId: 42,
    nodeId: "R_exact",
    token: "sentinel-secret",
  };
  const requests: string[] = [];
  const prepare = githubPreparer(repo, target, async (url, init) => {
    assert.equal(init?.redirect, "manual");
    assert.equal(init?.method, "POST");
    assert.equal(
      new Headers(init.headers).get("Authorization"),
      "Bearer " + target.token,
    );
    assert.ok(init.signal);
    assert.doesNotMatch(String(init.body), /sentinel-secret/);
    const body = JSON.parse(String(init.body));
    requests.push(String(url));
    if (url === "https://api.github.com/graphql") {
      const oid = body.variables.oid;
      assert.equal(body.variables.id, target.nodeId);
      assert.match(body.query, /^query Candidate/);
      return Response.json({
        data: {
          node: {
            databaseId: 42,
            object: {
              oid,
              tree: { oid: tree(oid) },
              parents: {
                totalCount: 1,
                nodes: [{ oid: git("rev-parse", oid + "^") }],
              },
            },
          },
        },
      });
    }
    if (url === "https://api.github.com/repositories/42/git/trees") {
      assert.deepEqual(body, {
        base_tree: tree(base),
        tree: [
          {
            path: "packages/demo/package.yaml",
            mode: "100644",
            type: "blob",
            sha: git("rev-parse", head + ":packages/demo/package.yaml"),
          },
        ],
      });
      return Response.json({ sha: tree(tip) });
    }
    assert.equal(url, "https://api.github.com/repositories/42/git/commits");
    assert.equal(body.tree, tree(tip));
    assert.deepEqual(body.parents, [base]);
    assert.equal(body.message, "reviewed\n");
    assert.equal(body.author.name, "Reviewer Test");
    return Response.json({ sha: tip });
  });
  assert.equal(await prepare(parent, head), head);
  assert.equal(requests.length, 1);
  requests.length = 0;
  assert.equal(await prepare(base, head), tip);
  assert.deepEqual(
    requests.map((r) => r.split("/").at(-1)),
    ["graphql", "trees", "commits", "graphql"],
  );
});
test("handoff stops at the first mismatched or ambiguous GitHub response", async (t) => {
  const { repo, git, commit, parent, head } = fixture(t);
  const base = commit("README.md", "advance");
  const tip = prepareCandidate(repo, base, head);
  const tree = (oid: string) => git("rev-parse", oid + "^{tree}");
  const target = {
    repositoryId: 42,
    nodeId: "R_exact",
    token: "sentinel-secret",
  };
  const proof = (oid: string, p: string, databaseId = 42) => ({
    data: {
      node: {
        databaseId,
        object: {
          oid,
          tree: { oid: tree(oid) },
          parents: { totalCount: 1, nodes: [{ oid: p }] },
        },
      },
    },
  });
  for (const [stop, bad] of [
    [0, proof(head, parent, 43)],
    [0, proof(head, base)],
    [0, new Response(null, { status: 302 })],
    [0, new Error(target.token)],
    [1, { sha: tree(parent) }],
    [2, { sha: head }],
    [3, proof(tip, parent)],
    [3, proof(head, base)],
    [3, { ...proof(tip, base), errors: [{}] }],
  ] as const) {
    const responses = [
      proof(head, parent),
      { sha: tree(tip) },
      { sha: tip },
      proof(tip, base),
    ];
    let calls = 0;
    const prepare = githubPreparer(repo, target, async () => {
      const i = calls++;
      const value = i === stop ? bad : responses[i];
      if (value instanceof Error) throw value;
      return value instanceof Response ? value : Response.json(value);
    });
    await assert.rejects(
      prepare(base, head),
      (e) => e instanceof Error && !e.message.includes(target.token),
    );
    assert.equal(calls, stop + 1);
  }
});

test("workflow changes stop both direct and behind handoffs before GitHub", async (t) => {
  const { repo, git, parent, commit } = fixture(t);
  git("switch", "-c", "mixed", parent);
  mkdirSync(join(repo, ".github/workflows"), { recursive: true });
  writeFileSync(join(repo, "packages/demo/package.yaml"), "new release");
  git("add", "packages");
  const head = commit(".github/workflows/ci.yml", "changed check");
  git("switch", "main");
  const advanced = commit("README.md", "advance");
  let requests = 0;
  const prepare = githubPreparer(
    repo,
    { repositoryId: 42, nodeId: "R_exact", token: "dummy" },
    async () => {
      requests++;
      throw new Error("unexpected request");
    },
  );
  for (const base of [parent, advanced]) {
    await assert.rejects(prepare(base, head), /outside-scope/);
    assert.deepEqual(trialCandidate(base, head, repo), {
      state: "outside-scope",
    });
  }
  assert.equal(requests, 0);
});

test("a clean content merge cannot substitute a new blob for the reviewed file", (t) => {
  const { repo, git, commit } = fixture(t);
  const original = "first\nkeep\nthese\nlines\nlast\n";
  const parent = commit("README.md", original);
  git("switch", "-c", "doc", parent);
  const head = commit("README.md", original.replace("first", "reviewed"));
  git("switch", "main");
  const base = commit("README.md", original.replace("last", "concurrent"));
  const merged = git("merge-tree", "--write-tree", base, head);
  assert.equal(
    git("show", merged + ":README.md"),
    "reviewed\nkeep\nthese\nlines\nconcurrent",
  );
  assert.equal(trialCandidate(base, head, repo).state, "changed-delta");
  assert.throws(() => prepareCandidate(repo, base, head), /changed-delta/);
});

test("Git rename detection cannot redirect a reviewed edit", (t) => {
  const { repo, git, commit } = fixture(t);
  mkdirSync(join(repo, "docs"));
  const parent = commit("docs/original.md", "original text");
  git("switch", "-c", "edit", parent);
  const head = commit("docs/original.md", "reviewed edit");
  git("switch", "main");
  git("mv", "docs/original.md", "docs/moved.md");
  git("commit", "-qm", "rename");
  const base = git("rev-parse", "HEAD");
  const merged = git("merge-tree", "--write-tree", base, head);
  assert.equal(git("show", merged + ":docs/moved.md"), "reviewed edit");
  assert.equal(trialCandidate(base, head, repo).state, "changed-delta");
});

test("direct changes reject symlinks and oversized deltas", (t) => {
  const { repo, git, parent } = fixture(t);
  symlinkSync("../../README.md", join(repo, "packages/demo/link"));
  git("add", "packages");
  git("commit", "-qm", "link");
  assert.throws(
    () => prepareCandidate(repo, parent, git("rev-parse", "HEAD")),
    /outside-scope/,
  );
  git("switch", "-c", "large", parent);
  for (let i = 0; i < 101; i++)
    writeFileSync(join(repo, "packages/demo", String(i)), "data");
  git("add", "packages");
  git("commit", "-qm", "large");
  assert.throws(
    () => prepareCandidate(repo, parent, git("rev-parse", "HEAD")),
    /outside-scope/,
  );
});

test("a replay preserves reviewed executable additions and deletions", (t) => {
  const { repo, git, parent, commit } = fixture(t);
  git("switch", "-c", "replace", parent);
  const path = "packages/demo/check.sh";
  writeFileSync(join(repo, path), "exit 0\n", { mode: 0o755 });
  git("add", "--chmod=+x", path);
  git("rm", "packages/demo/package.yaml");
  git("commit", "-qm", "replace");
  const head = git("rev-parse", "HEAD");
  git("switch", "main");
  const base = commit("README.md", "advance");
  const { tip, entries } = prepareCandidateTree(repo, base, head);
  assert.notEqual(tip, head);
  assert.deepEqual(entries, [
    {
      path,
      mode: "100755",
      type: "blob",
      sha: git("rev-parse", head + ":" + path),
    },
    {
      path: "packages/demo/package.yaml",
      mode: "100644",
      type: "blob",
      sha: null,
    },
  ]);
});
