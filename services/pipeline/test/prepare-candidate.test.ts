import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import { gitEnv } from "../src/git.ts";
import { prepareCandidate } from "../src/prepare-candidate.ts";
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
  const base = commit("note", "one");
  git("switch", "pr");
  const extra = commit("note", "two");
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
  const conflict = commit("note", "conflicting");
  assert.throws(() => prepareCandidate(repo, base, conflict));
  assert.equal(git("rev-parse", "main"), base);
});
