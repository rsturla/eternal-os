import { execFileSync } from "node:child_process";
import { positiveInteger, requireState, sha } from "../src/evidence.ts";
import { githubEnv, gitEnv, safeRepository } from "../src/git.ts";
import type { Change } from "../src/one-change.ts";
export type Source = { repository: string; token: string } | { local: string };

// The caller creates an empty directory. Only offline tests use a local remote.
export function fetchPreview(repo: string, source: Source, change: Change) {
  const ref = "refs/pull/" + positiveInteger.parse(change.pr) + "/head";
  const expected = sha.parse(change.head);
  if ("repository" in source)
    requireState(
      safeRepository(source.repository) && /^\S+$/.test(source.token),
      "invalid preview source",
    );
  const url =
    "local" in source
      ? source.local
      : "https://github.com/" + source.repository + ".git";
  const git = (args: string[], env = gitEnv()) =>
    execFileSync("git", args, {
      cwd: repo,
      env,
      timeout: 20000,
      stdio: "pipe",
      encoding: "utf8",
    }).trim();
  git(["init", "--bare", "--template="]);
  git(
    [
      "fetch",
      "--no-tags",
      "--no-recurse-submodules",
      "--depth=2",
      "--",
      url,
      ref,
    ],
    "local" in source ? gitEnv() : githubEnv(source.token),
  );
  requireState(
    git(["rev-parse", "FETCH_HEAD"]) === expected,
    "preview head moved",
  );
}
