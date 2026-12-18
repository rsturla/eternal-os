import { execFileSync } from "node:child_process";
import { gitEnv } from "./git.ts";
import { requireState, sha } from "./evidence.ts";

export class ManualReview extends Error {
  readonly reason: "outside-scope" | "changed-delta";
  constructor(reason: ManualReview["reason"]) {
    super(reason);
    this.reason = reason;
  }
}

// Use the original reviewed blobs for GitHub's tree request. Direct children
// must pass the same policy even though they need no upload.
function reviewedEntries(diff: Buffer) {
  const fields = diff.toString("utf8").split("\0");
  requireState(fields.pop() === "" && fields.length > 0, "empty change");
  if (fields.length > 200 || fields.length % 2 !== 0)
    throw new ManualReview("outside-scope");
  const entries = [];
  for (let i = 0; i < fields.length; i += 2) {
    const header =
      /^:(000000|100644|100755) (000000|100644|100755) [0-9a-f]{40} ([0-9a-f]{40}) ([AMD])$/.exec(
        fields[i]!,
      );
    const path = fields[i + 1]!;
    if (
      !header ||
      path.includes("\ufffd") ||
      !(
        path === "README.md" ||
        /^docs\/[\w.-]+\.md$/.test(path) ||
        /^packages\/[^/]+\//.test(path)
      )
    )
      throw new ManualReview("outside-scope");
    const deleted = header[4] === "D";
    entries.push({
      path,
      mode: deleted ? header[1]! : header[2]!,
      type: "blob",
      sha: deleted ? null : header[3]!,
    });
  }
  return entries;
}

export function prepareCandidate(repo: string, base: string, head: string) {
  return prepareCandidateTree(repo, base, head).tip;
}

// The runner owns this object store. Never check out the PR or update a ref.
export function prepareCandidateTree(repo: string, base: string, head: string) {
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
  function delta(from: string, to: string) {
    return git(
      "diff-tree",
      "-r",
      "--raw",
      "--no-commit-id",
      "--no-renames",
      "--no-abbrev",
      "--ignore-submodules=none",
      "-z",
      from,
      to,
      "--",
    );
  }
  const reviewed = delta(parent, head);
  const entries = reviewedEntries(reviewed);
  if (parent === base) return { tip: head, entries };
  // Match planner.inputs.check_overlap: two changes to a recipe conflict
  // even if they edit different files. Compare raw paths, including renames.
  const concurrent = git(
    "diff-tree",
    "-r",
    "--no-commit-id",
    "--name-only",
    "--no-renames",
    "--ignore-submodules=none",
    "-z",
    parent,
    base,
    "--",
    "packages",
  )
    .toString("utf8")
    .split("\0");
  const recipe = (path: string) =>
    /^packages\/([^/]+)\/(?!README\.md$)/.exec(path)?.[1];
  const changed = new Set(concurrent.map(recipe).filter(Boolean));
  for (const { path } of entries) {
    const name = recipe(path);
    requireState(!name || !changed.has(name), "overlapping recipe changes");
  }
  const tree = oid("merge-tree", "--write-tree", base, head);
  // A clean merge can synthesize blobs or move an edit to a renamed
  // path. Compare both modes, both blob IDs and the raw path of every edit.
  if (!delta(base, tree).equals(reviewed))
    throw new ManualReview("changed-delta");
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
  const tip = sha.parse(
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
  return { tip, entries };
}
