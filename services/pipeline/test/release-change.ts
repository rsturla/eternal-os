import { execFileSync } from "node:child_process";
import { gitEnv } from "../src/git.ts";
import { requireState, sha } from "../src/evidence.ts";

const recipe = "packages/basesystem/package.yaml";
function git(repo: string, ...args: string[]) {
  return execFileSync("git", ["-C", repo, ...args], {
    env: gitEnv(),
    timeout: 20000,
    stdio: "pipe",
  });
}

// Derive the only permitted recipe from trusted bytes, without parsing PR YAML.
export function verifyReleaseChange(
  repo: string,
  parent: string,
  head: string,
  trustedRepo: string,
  trustedCommit: string,
): void {
  for (const id of [parent, head, trustedCommit]) sha.parse(id);
  const parents = git(repo, "rev-list", "--parents", "-n", "1", head)
    .toString()
    .trim();
  requireState(parents === head + " " + parent, "head is not a direct child");

  const diff = git(
    repo,
    "diff-tree",
    "--no-renames",
    "--no-abbrev",
    "-r",
    "-z",
    parent,
    head,
  ).toString("latin1");
  const [header, path, end, ...extra] = diff.split("\0");
  requireState(
    /^:100644 100644 [0-9a-f]{40} [0-9a-f]{40} M$/.test(header ?? "") &&
      path === recipe &&
      end === "" &&
      extra.length === 0,
    "invalid release change",
  );

  const trusted = git(
    trustedRepo,
    "cat-file",
    "blob",
    trustedCommit + ":" + recipe,
  );
  requireState(
    git(trustedRepo, "cat-file", "-t", trustedCommit)
      .toString("utf8")
      .trim() === "commit",
    "invalid trusted commit",
  );
  requireState(
    git(repo, "cat-file", "blob", parent + ":" + recipe).equals(trusted),
    "untrusted parent recipe",
  );

  // Latin-1 preserves every byte, including non-UTF-8 input.
  const source = trusted.toString("latin1");
  const release = /^  release: ([0-9]+)$/gm;
  requireState(source.match(release)?.length === 1, "invalid release line");
  const expected = source.replace(
    release,
    (_, value: string) => "  release: " + (BigInt(value) + 1n),
  );
  requireState(
    git(repo, "cat-file", "blob", head + ":" + recipe).equals(
      Buffer.from(expected, "latin1"),
    ),
    "release did not increment by one",
  );
}
