import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fetchPreview } from "./fetch-preview.ts";
import { gitEnv } from "../src/git.ts";

test("a pinned preview fetch selects only the requested PR and its parent", async (t) => {
  const root = await mkdtemp(join(tmpdir(), "preview-fetch-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const source = join(root, "source");
  const target = await mkdtemp(join(root, "bare-"));
  const git = (cwd: string, ...args: string[]) =>
    execFileSync("git", args, { cwd, env: gitEnv(), encoding: "utf8" }).trim();
  git(root, "init", "-q", "-b", "main", source);
  const commit = () => {
    git(
      source,
      "-c",
      "user.name=Test",
      "-c",
      "user.email=test@example.invalid",
      "commit",
      "--allow-empty",
      "-qm",
      "test",
    );
    return git(source, "rev-parse", "HEAD");
  };
  const parent = commit(),
    head = commit();
  git(source, "update-ref", "refs/pull/3/head", head);
  const other = commit();
  const change = { pr: 3, head, parent, policy: "a".repeat(64) };
  fetchPreview(target, { local: source }, change);
  assert.equal(git(target, "rev-parse", "FETCH_HEAD^"), parent);
  assert.equal(git(target, "rev-parse", "--is-bare-repository"), "true");
  assert.equal(git(target, "for-each-ref"), "");
  git(source, "update-ref", "refs/pull/3/head", other);
  const moved = await mkdtemp(join(root, "moved-"));
  assert.throws(
    () => fetchPreview(moved, { local: source }, change),
    /preview head moved/,
  );
});
