import { execFileSync } from "node:child_process";
import { gitEnv } from "./git.ts";
import { requireState, sha } from "./evidence.ts";

// The runner owns this object store. Never check out the PR or update a ref.
export function prepareCandidate(
  repo: string,
  base: string,
  head: string,
): string {
  sha.parse(base);
  sha.parse(head);
  const env = { ...gitEnv(), GIT_NO_LAZY_FETCH: "1" };
  function git(...args: string[]) {
    return execFileSync("git", args, {
      cwd: repo,
      env,
      timeout: 15000,
      stdio: "pipe",
      maxBuffer: 4194304,
    });
  }
  function oid(...args: string[]) {
    return sha.parse(
      git(...args)
        .toString()
        .trim(),
    );
  }
  const lineage = git("rev-list", "-1", "--parents", head)
    .toString()
    .trim()
    .split(" ");
  requireState(
    lineage.length === 2 && lineage[0] === head,
    "expected a single-parent PR commit",
  );
  const parent = sha.parse(lineage[1]);
  requireState(
    oid("merge-base", base, head) === parent,
    "not a single change against this base",
  );
  const baseTree = oid("rev-parse", base + "^{tree}");
  if (parent === base) {
    requireState(
      oid("rev-parse", head + "^{tree}") !== baseTree,
      "empty change",
    );
    return head;
  }
  // Match planner.inputs.check_overlap: two changes to a recipe conflict
  // even if they edit different files. Compare raw paths, including renames.
  function packages(tip: string) {
    const files = git(
      "diff-tree",
      "-r",
      "--no-commit-id",
      "--name-only",
      "--no-renames",
      "-z",
      parent,
      tip,
      "--",
      "packages",
    ).toString("latin1");
    const names = new Set<string>();
    for (const path of files.split("\0")) {
      const match = /^packages\/([^/]+)\/(?!README\.md$)/.exec(path);
      if (match) names.add(match[1]!);
    }
    return names;
  }
  const changed = packages(base);
  for (const name of packages(head))
    requireState(!changed.has(name), "overlapping recipe changes");
  const tree = oid("merge-tree", "--write-tree", base, head);
  requireState(tree !== baseTree, "empty change");
  // Preserve the reviewed author and message. Pin committer and time so
  // independent runners prepare the same object. Never copy a stale signature.
  const [name, email, date] = git(
    "show",
    "-s",
    "--format=%an%x00%ae%x00%aI",
    head,
  )
    .toString()
    .trimEnd()
    .split("\0");
  requireState(name && email && date, "invalid commit author");
  return sha.parse(
    execFileSync("git", ["commit-tree", tree, "-p", base], {
      cwd: repo,
      env: {
        ...env,
        GIT_AUTHOR_NAME: name,
        GIT_AUTHOR_EMAIL: email,
        GIT_AUTHOR_DATE: date,
        GIT_COMMITTER_NAME: "Eternal Pipeline",
        GIT_COMMITTER_EMAIL: "pipeline@eternal.invalid",
        GIT_COMMITTER_DATE: date,
      },
      input: git("show", "-s", "--format=format:%B", head),
      timeout: 15000,
      stdio: "pipe",
      encoding: "utf8",
    }).trim(),
  );
}
