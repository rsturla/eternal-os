import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import {
  mkdtempSync,
  rmSync,
  writeFileSync,
  mkdirSync,
  symlinkSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { selectPackages } from "./shadow-selection.ts";

test("the trusted selector ignores working files and candidate scripts", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "selection-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const git = (...args: string[]) =>
    execFileSync("git", args, {
      cwd: dir,
      encoding: "utf8",
      stdio: "pipe",
      env: {
        PATH: process.env.PATH,
        GIT_CONFIG_NOSYSTEM: "1",
        GIT_CONFIG_GLOBAL: "/dev/null",
      },
    }).trim();
  git("init", "-q");
  function commit() {
    git("add", "-A");
    git(
      "-c",
      "user.email=test@example.org",
      "-c",
      "user.name=Test",
      "commit",
      "-qm",
      "change",
    );
    return git("rev-parse", "HEAD");
  }
  const recipe = join(dir, "packages/demo/package.yaml");
  mkdirSync(join(dir, "packages/demo"), { recursive: true });
  writeFileSync(recipe, "initial");
  writeFileSync(join(dir, ".rpmx-canary"), "demo");
  const base = commit();
  writeFileSync(join(dir, "README.md"), "docs");
  const docs = commit();
  writeFileSync(recipe, "updated");
  mkdirSync(join(dir, "scripts/eternal_build/planner"), { recursive: true });
  writeFileSync(
    join(dir, "scripts/eternal_build/planner/inputs.py"),
    "raise RuntimeError()",
  );
  const change = commit();
  writeFileSync(join(dir, ".rpmx-revision"), "new tool");
  const tool = commit();
  writeFileSync(join(dir, ".rpmx-canary"), "wrong");
  writeFileSync(recipe, "dirty");
  assert.deepEqual(selectPackages(base, docs, dir), []);
  assert.deepEqual(selectPackages(docs, change, dir), ["demo"]);
  assert.deepEqual(selectPackages(change, tool, dir), ["demo"]);
  assert.throws(() => selectPackages(base, change, dir));
  assert.throws(() => selectPackages(base, "0".repeat(40), dir));
  rmSync(recipe);
  assert.throws(() => selectPackages(tool, commit(), dir));
  symlinkSync("/etc/passwd", recipe);
  const link = commit();
  assert.throws(() => selectPackages(git("rev-parse", "HEAD^"), link, dir));
});
