// Conditional Git ref transport. GitCli runs the git command in a trusted
// external process, so this module must stay outside the Worker bundle.
// The Git interface is the seam. A Worker-side adapter would use fetch and
// live in its own module.
//
// Result meanings:
// accepted - Git moved the branch to the tip.
// rejected - Nothing landed. The tip is not a descendant of the parent, or
//   Git refused the conditional update.
// expired - The send deadline passed. Nothing was sent.
// unavailable - Git could not check ancestry. No update was sent.
// unknown - The update was interrupted. Reconcile before further writes.
import { isAbsolute } from "node:path";
import { execFile } from "node:child_process";
import { requireState, sha } from "./evidence.ts";

export type Intent = {
  attempt: number;
  parent: string;
  tip: string;
  sendBefore: number;
};
export type Result =
  "accepted" | "rejected" | "unknown" | "expired" | "unavailable";

export interface Git {
  read(): Promise<string>;
  push(intent: Intent): Promise<Result>;
}

// The operator configures one target. An intent cannot select a branch.
export interface Remote {
  gitDir: string;
  branch: string;
  commandTimeoutMs?: number;
}

type Run = { status: number | null; stdout: string; stderr: string };

function git(remote: Remote, args: string[], budget = Infinity): Promise<Run> {
  return new Promise((resolve) => {
    execFile(
      "git",
      ["--git-dir", remote.gitDir, ...args],
      { timeout: Math.min(remote.commandTimeoutMs ?? 10_000, budget) },
      (error, stdout, stderr) => {
        resolve({
          status: error
            ? typeof error.code === "number"
              ? error.code
              : null
            : 0,
          stdout: String(stdout),
          stderr: String(stderr),
        });
      },
    );
  });
}

// Accept a conservative subset of Git branch names.
function safeBranch(branch: string) {
  return branch
    .split("/")
    .every(
      (part) =>
        /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(part) &&
        !part.includes("..") &&
        !part.endsWith(".") &&
        !part.endsWith(".lock"),
    );
}

export class GitCli implements Git {
  readonly #remote: Remote;
  constructor(remote: Remote) {
    requireState(
      isAbsolute(remote.gitDir),
      "absolute repository path required",
    );
    requireState(safeBranch(remote.branch), "unsafe branch name");
    this.#remote = { ...remote };
  }
  async read() {
    const r = await git(this.#remote, [
      "rev-parse",
      "--verify",
      `refs/heads/${this.#remote.branch}`,
    ]);
    requireState(r.status === 0, `cannot read branch: ${r.stderr.trim()}`);
    const oid = sha.safeParse(r.stdout.trim());
    requireState(oid.success, "cannot read branch: invalid object ID");
    return oid.data;
  }
  async push(intent: Intent): Promise<Result> {
    requireState(Number.isSafeInteger(intent.sendBefore), "invalid deadline");
    // The transport sends only the two object ids. Git never sees the
    // attempt. The writer binds the attempt to the ids.
    requireState(
      Number.isSafeInteger(intent.attempt) && intent.attempt > 0,
      "invalid attempt",
    );
    requireState(
      sha.safeParse(intent.parent).success && sha.safeParse(intent.tip).success,
      "invalid object ids",
    );
    const budget = intent.sendBefore - Date.now();
    if (budget <= 0) return "expired";
    // A failed read cannot have changed the branch. Only a failed write
    // can leave an uncertain outcome.
    const ancestry = await git(
      this.#remote,
      ["merge-base", "--is-ancestor", intent.parent, intent.tip],
      budget,
    );
    const remaining = intent.sendBefore - Date.now();
    if (remaining <= 0) return "expired";
    if (ancestry.status === 1) return "rejected";
    if (ancestry.status !== 0) return "unavailable";
    const update = await git(
      this.#remote,
      [
        "update-ref",
        "--no-deref",
        `refs/heads/${this.#remote.branch}`,
        intent.tip,
        intent.parent,
      ],
      remaining,
    );
    if (update.status === null) return "unknown";
    return update.status === 0 ? "accepted" : "rejected";
  }
}
